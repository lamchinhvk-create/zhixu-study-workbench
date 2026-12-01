"""Regression tests for selectable reference paper templates and DOCX execution."""
from __future__ import annotations

import gc
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _make_sample_docx(path: Path, *, keywords: str = "关键词：深度学习；图像识别；卷积神经网络",
                      chapters: str = "numeric") -> None:
    doc = Document()
    doc.add_paragraph("基于图网络的多模态推荐系统研究")
    doc.add_paragraph("摘要：本文研究基于图神经网络的多模态推荐系统，通过联合建模结构与语义特征提升推荐准确性。")
    doc.add_paragraph(keywords)
    if chapters == "humanities":
        doc.add_paragraph("一、问题的提出与界定")
        doc.add_paragraph("（一）适格主体认定")
        doc.add_paragraph("（一）这是一段超过常规标题长度且以句号结尾的正文说明文字，用来确认程序不会把较长条文误判为二级标题。")
    else:
        doc.add_paragraph("第 1 章 引言")
        doc.add_paragraph("1.1 研究背景")
        doc.add_paragraph("1.1.1 问题定义")
        doc.add_paragraph("本文分析多模态特征对齐问题 [1]。")
    doc.add_paragraph("图 1 系统总体架构图")
    doc.add_paragraph("参考文献")
    doc.add_paragraph("[1] 朱世杰. 基于图网络的多模态推荐系统的研究[D]. 苏州: 苏州大学, 2025.")
    doc.save(str(path))


def _fake_docx_to_pdf(_src: str, dst: str) -> str:
    Path(dst).write_bytes(b"%PDF-1.4\n%stub\n")
    return "word"


class PaperProfilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old_data = os.environ.get("ZHIXU_DATA_DIR")
        os.environ["ZHIXU_DATA_DIR"] = self.tmp.name
        import config
        import db
        import officedoc
        import paper
        import app as app_mod

        config.DATA_DIR = Path(self.tmp.name)
        config.UPLOAD_DIR = config.DATA_DIR / "uploads"
        config.EXPORT_DIR = config.DATA_DIR / "exports"
        config.TMP_DIR = config.DATA_DIR / "tmp"
        config.CONFIG_PATH = config.DATA_DIR / "config.json"
        config.DB_PATH = config.DATA_DIR / "app.db"
        config.ensure_dirs()
        db.init_db()
        self.config = config
        self.paper = paper
        self.app = app_mod
        self.pdf_patch = patch.object(officedoc, "docx_to_pdf", side_effect=_fake_docx_to_pdf)
        self.pdf_patch.start()

    def tearDown(self):
        self.pdf_patch.stop()
        gc.collect()
        if self.old_data is None:
            os.environ.pop("ZHIXU_DATA_DIR", None)
        else:
            os.environ["ZHIXU_DATA_DIR"] = self.old_data
        self.tmp.cleanup()

    def test_list_profiles_and_defaults(self):
        res = self.app.list_paper_profiles()
        ids = [p["profile_id"] for p in res["profiles"]]
        self.assertEqual(res["default_profile_id"], "generic-cn-course-paper-v1")
        for expected in (
            "generic-cn-course-paper-v1",
            "tsinghua-thesis-v1",
            "gbt7713-2006-thesis-v1",
            "engineering-thesis-v1",
            "economics-mgmt-thesis-v1",
            "humanities-law-thesis-v1",
        ):
            self.assertIn(expected, ids)

    def test_unknown_profile_rejected(self):
        src = self.config.upload_dir() / "sample.docx"
        _make_sample_docx(src)
        job = self.paper.create_job("sample.docx", str(src), self.paper._sha256_file(src))
        with self.assertRaises(self.paper.AppError) as ctx:
            self.paper.check(job["paper_id"], "builtin", None, profile_id="non-existent-template")
        self.assertEqual(ctx.exception.code, "invalid_request")

    def test_tsinghua_profile_check_and_execute(self):
        src = self.config.upload_dir() / "thu.docx"
        _make_sample_docx(src)
        job = self.paper.create_job("thu.docx", str(src), self.paper._sha256_file(src))

        checked = self.app.check_paper(
            job["paper_id"],
            {"profile_mode": "builtin", "profile_id": "tsinghua-thesis-v1"},
        )
        self.assertEqual(checked["profile_id"], "tsinghua-thesis-v1")
        self.assertIn("清华大学", checked["profile_name"])
        self.assertTrue(any(
            i["code"] == "BODY_STYLE" and i["property"] == "line_spacing" and "20" in i["expected"]
            for i in checked["issues"]
        ))

        result = self.paper.execute(job["paper_id"])
        self.assertEqual(result["status"], "corrected")
        out_path = self.config.export_dir() / f"{job['paper_id']}_corrected.docx"
        out_doc = Document(str(out_path))
        sec = out_doc.sections[0]
        self.assertAlmostEqual(sec.top_margin.mm, 30.0, delta=0.5)
        self.assertAlmostEqual(sec.left_margin.mm, 30.0, delta=0.5)
        self.assertAlmostEqual(out_doc.paragraphs[0].runs[0].font.size.pt, 26.0, delta=0.1)
        self.assertAlmostEqual(out_doc.paragraphs[3].runs[0].font.size.pt, 16.0, delta=0.1)
        self.assertAlmostEqual(out_doc.paragraphs[5].runs[0].font.size.pt, 13.0, delta=0.1)
        body_p = out_doc.paragraphs[6]
        self.assertAlmostEqual(body_p.runs[0].font.size.pt, 12.0, delta=0.1)
        self.assertAlmostEqual(body_p.paragraph_format.line_spacing.pt, 20.0, delta=0.2)
        self.assertAlmostEqual(out_doc.paragraphs[7].runs[0].font.size.pt, 11.0, delta=0.1)

        recheck_job = self.paper.create_job("thu_out.docx", str(out_path), self.paper._sha256_file(out_path))
        rechecked = self.paper.check(recheck_job["paper_id"], "builtin", None, profile_id="tsinghua-thesis-v1")
        self.assertEqual(rechecked["issues"], [])

    def test_gbt7713_keywords_and_margins(self):
        src = self.config.upload_dir() / "gb.docx"
        _make_sample_docx(src, keywords="关键词：知识图谱；多模态；推荐系统；图神经网络；表示学习；对比学习")
        job = self.paper.create_job("gb.docx", str(src), self.paper._sha256_file(src))

        thu_chk = self.paper.check(job["paper_id"], "builtin", None, profile_id="tsinghua-thesis-v1")
        self.assertTrue(any(i["code"] == "KEYWORDS_COUNT" for i in thu_chk["issues"]))

        gb_chk = self.paper.check(job["paper_id"], "builtin", None, profile_id="gbt7713-2006-thesis-v1")
        self.assertFalse(any(i["code"] == "KEYWORDS_COUNT" for i in gb_chk["issues"]))

        self.paper.execute(job["paper_id"])
        out_doc = Document(str(self.config.export_dir() / f"{job['paper_id']}_corrected.docx"))
        sec = out_doc.sections[0]
        self.assertAlmostEqual(sec.top_margin.mm, 25.0, delta=0.5)
        self.assertAlmostEqual(sec.bottom_margin.mm, 20.0, delta=0.5)
        self.assertAlmostEqual(out_doc.paragraphs[0].runs[0].font.size.pt, 22.0, delta=0.1)

    def test_humanities_headings_and_upload_merge_on_base(self):
        src = self.config.upload_dir() / "law.docx"
        _make_sample_docx(src, chapters="humanities")
        job = self.paper.create_job("law.docx", str(src), self.paper._sha256_file(src))

        chk = self.paper.check(job["paper_id"], "builtin", None, profile_id="humanities-law-thesis-v1")
        self.paper.execute(job["paper_id"])
        out_doc = Document(str(self.config.export_dir() / f"{job['paper_id']}_corrected.docx"))
        self.assertAlmostEqual(out_doc.paragraphs[3].runs[0].font.size.pt, 16.0, delta=0.1)
        self.assertAlmostEqual(out_doc.paragraphs[4].runs[0].font.size.pt, 14.0, delta=0.1)
        self.assertAlmostEqual(out_doc.paragraphs[5].runs[0].font.size.pt, 12.0, delta=0.1)

        merged_chk = self.paper.check(
            job["paper_id"],
            "upload",
            {"styles": {"body": {"font_size_pt": 11}}},
            profile_id="tsinghua-thesis-v1",
        )
        self.assertNotEqual(merged_chk["profile_digest"], chk["profile_digest"])
        self.paper.execute(job["paper_id"])
        merged_doc = Document(str(self.config.export_dir() / f"{job['paper_id']}_corrected.docx"))
        self.assertAlmostEqual(merged_doc.sections[0].top_margin.mm, 30.0, delta=0.5)
        self.assertAlmostEqual(merged_doc.paragraphs[5].runs[0].font.size.pt, 11.0, delta=0.1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
