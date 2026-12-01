"""无标题层级 PDF 的 AI 导图回退回归（临时 DATA_DIR，不调真实模型）。

覆盖：
- 模型不可用时，PDF 不再误报“无法结构式生成”，而是按正文和页码生成规则导图；
- 回退节点保留资料、页码与片段溯源，父子关系完整；
- 重新生成仍走正文回退；
- 结构式生成对 PDF 仍按既有契约拒绝，并提示改用 AI 导图。

运行：
    .venv\\Scripts\\python.exe scripts\\test_mindmap_pdf_fallback.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="zhixu_pdf_map_")
os.environ["ZHIXU_DATA_DIR"] = TMP
sys.path.insert(0, ROOT)

import app  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import llm  # noqa: E402
import mindmap  # noqa: E402

PASS = 0
FAILS: list[str] = []


def check(name: str, condition: bool, detail="") -> None:
    global PASS
    if condition:
        PASS += 1
        print(f"PASS  {name}")
    else:
        FAILS.append(name)
        print(f"FAIL  {name}  |  {str(detail)[:300]}")


def expect_error(name: str, code: str, fn) -> None:
    try:
        fn()
    except llm.AppError as exc:
        check(name, exc.code == code, f"{exc.code}: {exc.message}")
    except Exception as exc:  # noqa: BLE001
        check(name, False, f"{type(exc).__name__}: {exc}")
    else:
        check(name, False, "没有抛错")


def seed_pdf(zone_id: str, filename: str, page_count: int) -> tuple[str, list[str]]:
    now = db.now()
    doc_id = db.new_id()
    db.x(
        "INSERT INTO documents (id, zone_id, node_id, filename, ext, size, sha256, status, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (doc_id, zone_id, None, filename, ".pdf", 100, f"sha-{doc_id}", "ready", now),
    )
    chunk_ids: list[str] = []
    ordinal = 0
    for page in range(1, page_count + 1):
        for part in (1, 2):
            chunk_id = db.new_id()
            chunk_ids.append(chunk_id)
            db.x(
                "INSERT INTO chunks (id, document_id, zone_id, ordinal, heading_path, page, text, text_sha256)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    chunk_id,
                    doc_id,
                    zone_id,
                    ordinal,
                    None,
                    page,
                    f"{filename} 第 {page} 页第 {part} 段：导图正文证据。",
                    f"h-{chunk_id}",
                ),
            )
            ordinal += 1
    return doc_id, chunk_ids


def assert_tree(nodes: list[dict]) -> tuple[bool, str]:
    keys = {node["node_key"] for node in nodes}
    if len(keys) != len(nodes):
        return False, "存在重复 node_key"
    for node in nodes:
        if node["node_key"] == "root":
            if node.get("parent_key") is not None:
                return False, "根节点 parent_key 不为空"
        elif node.get("parent_key") not in keys:
            return False, f"父节点缺失：{node['node_key']}"
    return True, ""


try:
    db.init_db()
    zone = app.create_zone({"name": "PDF 无标题回退测试"})
    zone_id = zone["id"]
    doc_a, chunks_a = seed_pdf(zone_id, "5-1&2.pdf", 3)
    doc_b, chunks_b = seed_pdf(zone_id, "4-1.pdf", 2)
    all_chunks = set(chunks_a + chunks_b)

    calls = []

    def fail_model(*args, **kwargs):
        calls.append(kwargs.get("kind") or "mindmap")
        raise llm.ModelNotConfigured("model_not_configured", "未配置模型 API")

    original = llm.chat_json
    llm.chat_json = fail_model
    try:
        result = mindmap.generate(zone_id, [doc_a, doc_b], "PDF 概念导图", "concept")
    finally:
        llm.chat_json = original

    nodes = result["nodes"]
    check("模型不可用时 PDF 仍生成导图", len(nodes) > 3 and result.get("method") == "rule", result)
    warning = result.get("warning") or ""
    check("回退提示说明按正文生成", "正文" in warning and "结构式" not in warning, warning)
    check("不再误报无标题层级错误", "没有可用的标题层级" not in warning, warning)

    page_titles = [node["title"] for node in nodes if node["title"].startswith("第 ")]
    check("PDF 按页码生成节点", {"第 1 页", "第 2 页", "第 3 页"}.issubset(set(page_titles)), page_titles)

    doc_titles = {node["title"] for node in nodes}
    check("保留所选 PDF 资料节点", {"5-1&2.pdf", "4-1.pdf"}.issubset(doc_titles), doc_titles)

    tree_ok, tree_detail = assert_tree(nodes)
    check("回退节点父子关系完整", tree_ok, tree_detail)

    non_root = [node for node in nodes if node["node_key"] != "root"]
    check("非根节点均保留片段溯源",
          non_root and all(node.get("source_chunk_ids") for node in non_root),
          [(node["title"], node.get("source_chunk_ids")) for node in non_root[:5]])
    used_chunks = {chunk_id for node in nodes for chunk_id in (node.get("source_chunk_ids") or [])}
    check("正文片段全部进入导图", all_chunks.issubset(used_chunks), sorted(all_chunks - used_chunks))

    map_row = db.q1("SELECT generated_by FROM mindmaps WHERE id = ?", (result["mindmap_id"],))
    check("落库标记 generated_by=rule", map_row and map_row["generated_by"] == "rule", dict(map_row) if map_row else None)

    # 节点上限下，不能因为顺序截断丢掉整份资料；页码过多时压缩为连续页区间。
    doc_c, chunks_c = seed_pdf(zone_id, "6 页资料.pdf", 6)
    old_max = config.MINDMAP_MAX_NODES
    config.MINDMAP_MAX_NODES = 10
    llm.chat_json = fail_model
    try:
        capped = mindmap.generate(zone_id, [doc_a, doc_c], "有上限的导图", "concept")
    finally:
        llm.chat_json = original
        config.MINDMAP_MAX_NODES = old_max
    capped_titles = [node["title"] for node in capped["nodes"]]
    check("节点上限下仍保留每份资料", {"5-1&2.pdf", "6 页资料.pdf"}.issubset(set(capped_titles)), capped_titles)
    check("节点数不超过上限", len(capped["nodes"]) <= 10, capped_titles)
    check("过多页码压缩为连续页区间", any("–" in title for title in capped_titles), capped_titles)
    capped_chunks = {chunk_id for node in capped["nodes"] for chunk_id in (node.get("source_chunk_ids") or [])}
    check("压缩后正文片段不丢失", set(chunks_a + chunks_c).issubset(capped_chunks),
          sorted(set(chunks_a + chunks_c) - capped_chunks))
    capped_tree_ok, capped_tree_detail = assert_tree(capped["nodes"])
    check("压缩后父子关系完整", capped_tree_ok, capped_tree_detail)

    expect_error(
        "PDF 结构式生成仍按契约拒绝",
        "invalid_request",
        lambda: mindmap.generate(zone_id, [doc_a], "结构导图", "structure"),
    )

    calls.clear()
    llm.chat_json = fail_model
    try:
        regenerated = mindmap.regenerate(result["mindmap_id"])
    finally:
        llm.chat_json = original
    check("重新生成继续使用正文回退",
          regenerated.get("method") == "rule" and "正文" in (regenerated.get("warning") or ""),
          regenerated.get("warning"))
    regenerated_tree_ok, regenerated_tree_detail = assert_tree(regenerated["nodes"])
    check("重新生成后父子关系仍完整", regenerated_tree_ok, regenerated_tree_detail)
    check("重新生成未产生孤立或空节点",
          all(node.get("source_chunk_ids") for node in regenerated["nodes"] if node["node_key"] != "root"),
          regenerated["nodes"][:3])

    print(f"\n== {PASS} PASS / {len(FAILS)} FAIL")
    if FAILS:
        print("失败:", FAILS)
        sys.exit(1)
finally:
    shutil.rmtree(TMP, ignore_errors=True)