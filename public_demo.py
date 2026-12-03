"""Browser-scoped data for the public workbench demonstration."""

import hashlib
import hmac
import io
import os
import time
from contextvars import ContextVar
from uuid import UUID, uuid4

import db

COOKIE = "zhixu_demo_v2"
TTL = 4 * 60 * 60
MAX_FILE_BYTES = 3_900_000
active = ContextVar("public_demo", default=False)
SAMPLE_ZONE = "梯度下降"
SAMPLE_FILE = "梯度下降示例.pdf"
SAMPLE_PAGES = (
    ("Gradient descent", "Gradient descent finds a smaller loss by moving opposite the gradient.",
     "Update rule: next weight = current weight - learning rate * gradient."),
    ("Learning rate", "A small learning rate can make training slow.",
     "An overly large learning rate can overshoot the minimum and make the loss grow."),
)
SAMPLE_QUESTIONS = {
    "single_choice": (1, "梯度下降更新参数时朝哪个方向移动？",
                      ["梯度的反方向", "梯度的方向", "始终朝零移动"], "A", "沿梯度反方向有助于减小损失。"),
    "multiple_choice": (2, "学习率不合适时可能出现哪些现象？",
                        ["收敛很慢", "越过最小值", "损失函数自动变成常数"], ["A", "B"],
                        "学习率过小会拖慢训练，过大可能越过最小值。"),
    "true_false": (2, "学习率越大，损失一定降得越快。", [], False, "学习率过大时损失反而可能上升。"),
    "fill_blank": (1, "梯度下降沿梯度的______更新参数。", [], "反方向", "梯度指向局部上升最快的方向。"),
    "short_answer": (2, "为什么学习率不能设得太大？", [],
                     "更新步长过大可能越过最小值，使损失增加。", "学习率控制每次更新的步长。"),
    "calculation": (1, "当前参数是 3，学习率为 0.1，梯度为 2，下一次更新后的参数是多少？",
                     [], "2.8", "当前参数减去学习率与梯度之积，即 3 减 0.2。"),
}


def quiz_questions(types, mapping):
    pages = {item.get("page"): key for key, item in mapping.items() if item.get("filename") == SAMPLE_FILE}
    if len(pages) != len(SAMPLE_PAGES):
        return None
    questions = []
    for kind in types:
        page, stem, options, answer, explanation = SAMPLE_QUESTIONS[kind]
        questions.append({"type": kind, "stem": stem, "options": options, "answer": answer,
                          "explanation": explanation, "citations": [pages[page]]})
    return {"status": "ready", "requested_count": len(types), "generated_count": len(types),
            "questions": questions}


def enabled():
    return len(os.environ.get("ZHIXU_DEMO_SECRET", "")) >= 32 and bool(os.environ.get("ZHIXU_DATABASE_URL"))


def _sign(payload):
    secret = os.environ["ZHIXU_DEMO_SECRET"].encode()
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


def create_session():
    visitor = str(uuid4())
    expires_at = int(time.time()) + TTL
    payload = f"{visitor}.{expires_at}"
    return visitor, expires_at, f"{payload}.{_sign(payload)}"


def session_for(cookie):
    if not cookie or len(cookie) > 125:
        return None
    try:
        visitor, expiry, signature = cookie.split(".")
        if int(expiry) <= time.time() or not hmac.compare_digest(signature, _sign(f"{visitor}.{expiry}")):
            return None
        return str(UUID(visitor)), int(expiry)
    except (ValueError, TypeError):
        return None


def _pdf():
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    for title, *body in SAMPLE_PAGES:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        stream = DecodedStreamObject()
        lines = "\n".join(f"0 -30 Td ({line}) Tj" for line in body)
        stream.set_data(f"BT /F1 21 Tf 45 710 Td ({title}) Tj /F1 12 Tf\n{lines}\nET".encode("ascii"))
        page.replace_contents(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def seed():
    import rag

    zone, document, outline, conversation, message = (db.new_id() for _ in range(5))
    now = db.now()
    content = _pdf()
    checksum = hashlib.sha256(content).hexdigest()
    chunks = [{"heading_path": "梯度下降 Gradient descent" if index == 1 else "学习率 Learning rate",
               "page": index, "text": "\n".join(lines)}
              for index, lines in enumerate(SAMPLE_PAGES, 1)]
    markdown = ("# 梯度下降\n\n## 更新参数\n沿梯度的反方向移动以减小损失。\n\n"
                "## 学习率\n学习率控制更新步长，过小进展慢，过大可能越过最小值。\n")
    outline_bytes = markdown.encode()
    outline_chunks = rag._build_chunks(rag._parse_markdown(markdown)["sections"])
    with db.connect() as conn:
        conn.execute("INSERT INTO zones (id, name, created_at) VALUES (?, ?, ?)", (zone, SAMPLE_ZONE, now))
        conn.execute(
            "INSERT INTO documents (id, zone_id, filename, ext, size, sha256, status, page_count,"
            " chunk_count, page_index_version, created_at) VALUES (?, ?, ?, '.pdf', ?, ?, 'ready', 2, 2, ?, ?)",
            (document, zone, SAMPLE_FILE, len(content), checksum, rag.PAGE_INDEX_VERSION, now),
        )
        conn.execute("INSERT INTO demo_files (path, content) VALUES (?, ?)", (f"uploads/{document}.pdf", content))
        rag._write_chunks(conn, {"id": document, "zone_id": zone}, chunks)
        conn.execute(
            "INSERT INTO documents (id, zone_id, filename, ext, size, sha256, status, chunk_count, created_at)"
            " VALUES (?, ?, ?, '.md', ?, ?, 'ready', ?, ?)",
            (outline, zone, "梯度下降知识提纲.md", len(outline_bytes),
             hashlib.sha256(outline_bytes).hexdigest(), len(outline_chunks), now),
        )
        conn.execute("INSERT INTO demo_files (path, content) VALUES (?, ?)", (f"uploads/{outline}.md", outline_bytes))
        rag._write_chunks(conn, {"id": outline, "zone_id": zone}, outline_chunks)
        conn.execute("INSERT INTO conversations (id, zone_id, title, created_at) VALUES (?, ?, ?, ?)",
                     (conversation, zone, "梯度下降入门", now))
        conn.execute("INSERT INTO messages (id, conversation_id, role, content, status, created_at)"
                     " VALUES (?, ?, 'user', ?, 'answered', ?)",
                     (db.new_id(), conversation, "梯度下降怎样更新参数？", now))
        conn.execute("INSERT INTO messages (id, conversation_id, role, content, status, created_at)"
                     " VALUES (?, ?, 'assistant', ?, 'answered', ?)", (message, conversation,
                     "这是预置的演示回答。梯度下降沿梯度的反方向更新参数，更新步长由学习率决定。"
                     "点击 [e1] 可核对第 1 页的更新公式。", now))
        chunk = conn.execute("SELECT id, text_sha256 FROM chunks WHERE document_id = ? AND page = 1",
                             (document,)).fetchone()
        conn.execute("INSERT INTO citations (id, message_id, chunk_id, document_id, page, heading_path, snippet, text_hash)"
                     " VALUES (?, ?, ?, ?, 1, ?, ?, ?)", (db.new_id(), message, chunk["id"], document,
                     chunks[0]["heading_path"], rag.snippet(chunks[0]["text"]), chunk["text_sha256"]))
        conn.execute("INSERT INTO scholar_notes (id, zone_id, title, body, style, created_at, updated_at)"
                     " VALUES (?, ?, ?, ?, 'paper', ?, ?)",
                     (db.new_id(), zone, "梯度下降复习笔记",
                      "## 更新方向\n沿损失函数梯度的反方向更新参数。\n\n"
                      "## 学习率\n学习率控制步长。过小收敛较慢，过大可能越过最小值。", now, now))
