"""Per-request PostgreSQL transactions for the hosted workbench."""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID


_account: ContextVar[str | None] = ContextVar("database_account", default=None)
_demo_expires_at: ContextVar[int | None] = ContextVar("database_demo_expiry", default=None)


class DemoSessionExpired(Exception):
    pass


def current_account() -> str | None:
    """Return the verified user_id bound to the current request context."""
    return _account.get()


@contextmanager
def use_account(user_id: str, *, demo_expires_at: int | None = None):
    token = _account.set(str(UUID(user_id)))
    expiry_token = _demo_expires_at.set(demo_expires_at)
    try:
        yield
    finally:
        _demo_expires_at.reset(expiry_token)
        _account.reset(token)


class Connection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, params=()):
        return self.connection.execute(statement.replace("?", "%s"), params)

    def executemany(self, statement, params):
        if params:
            with self.connection.cursor() as cursor:
                cursor.executemany(statement.replace("?", "%s"), params)

    def commit(self):
        self.connection.commit()


def _application_row(cursor):
    fields = [column.name for column in cursor.description or ()]
    return lambda values: {key: value for key, value in zip(fields, values)
                           if key not in ("owner_id", "rowid")}


def _register_demo_session(connection, user_id: str, expires_at: int) -> None:
    # The cleanup job takes the exclusive variant of this lock before deleting an owner.
    connection.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 1))", (user_id,))
    active = connection.execute("SELECT to_timestamp(%s) > clock_timestamp() AS active", (expires_at,)).fetchone()
    if not active["active"]:
        raise DemoSessionExpired
    connection.execute("INSERT INTO demo_sessions (expires_at) VALUES (to_timestamp(%s))"
                       " ON CONFLICT (owner_id) DO NOTHING", (expires_at,))


@contextmanager
def connect():
    user_id = _account.get()
    if not user_id:
        raise RuntimeError("Cloud database requires an authenticated account")
    dsn = os.environ["ZHIXU_DATABASE_URL"]
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    if conninfo_to_dict(dsn).get("user", "").split(".", 1)[0] != "zhixu_app":
        raise RuntimeError("Cloud database must use the restricted zhixu_app role")
    with psycopg.connect(dsn, row_factory=_application_row, sslmode="require",
                         connect_timeout=8, prepare_threshold=None) as connection:
        connection.execute("SET LOCAL search_path TO zhixu, pg_catalog")
        connection.execute("SELECT set_config('zhixu.owner_id', %s, true)", (user_id,))
        expires_at = _demo_expires_at.get()
        if expires_at is not None:
            _register_demo_session(connection, user_id, expires_at)
        yield Connection(connection)
