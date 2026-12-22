# -*- coding: utf-8 -*-
"""再監査（2026-12-22、多機能版）で見つかった新しい問題への再現・回帰テスト。

各テストは修正前は失敗し、修正後は通ることを意図している。
- 【中】全角数字のメタデータ・注釈が、検出されても除去されない（無言の失敗）
- 【中】全面スキャン画像のページで、電話番号1件の墨消しがページ全体を消す
      （墨消し前の警告がない）
- 【低】CSV逃がしが NBSP（\xa0）付きの式に対応していない
"""
import csv
import io
import unittest

import fitz

from core.accounting_tools import (
    _escape_csv_formula,
    apply_pii_redactions,
    find_pii_candidates,
    voucher_rows_to_csv,
)


def _image_warnings(doc, selections):
    """墨消し範囲と重なる画像のあるページ番号を返す（遅延 import）。

    このヘルパー自体が修正対象のため、モジュール先頭ではなく
    ここで import する（修正前のコミットでは存在しない）。
    """
    from core.accounting_tools import pii_redact_image_warnings
    return pii_redact_image_warnings(doc, selections)


def _make_doc_with_lines(lines, pages=1):
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page(width=595, height=842)
        y = 80
        for line in lines:
            page.insert_text((72, y), line, fontsize=12, fontname="japan")
            y += 22
    return doc


def _full_white_pixmap(w, h):
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, w, h))
    pix.clear_with(255)
    return pix


class TestFullwidthMetadataAnnotation(unittest.TestCase):
    def test_fullwidth_author_is_redacted(self):
        """著者が全角の電話番号だけの場合、除去されて空になること。"""
        doc = _make_doc_with_lines(["本文には何もありません"])
        doc.set_metadata({"author": "０３-１２３４-５６７８"})
        cands = find_pii_candidates(doc)
        meta = [c for c in cands if c.get("source") == "metadata"]
        self.assertEqual([c["text"] for c in meta], ["03-1234-5678"])
        res = apply_pii_redactions(doc, meta)
        self.assertGreaterEqual(res.get("metadata_cleaned", 0), 1)
        author = doc.metadata.get("author", "")
        self.assertNotIn("０３", author)
        self.assertNotIn("03", author)

    def test_fullwidth_author_partial_keeps_other_text(self):
        """著者の一部が全角の電話番号の場合、他の文字は全角のまま残ること。"""
        doc = _make_doc_with_lines(["本文には何もありません"])
        doc.set_metadata({"author": "山田　０３-１２３４-５６７８"})
        cands = find_pii_candidates(doc)
        meta = [c for c in cands if c.get("source") == "metadata"]
        res = apply_pii_redactions(doc, meta)
        self.assertGreaterEqual(res.get("metadata_cleaned", 0), 1)
        # 名前と全角スペースは生のまま残り、電話番号だけ消えること。
        self.assertEqual(doc.metadata.get("author", ""), "山田　")

    def test_fullwidth_annotation_is_deleted(self):
        """注釈の内容が全角の電話番号の場合、注釈が削除されること。"""
        doc = _make_doc_with_lines(["本文には何もありません"])
        page = doc[0]
        page.add_text_annot(fitz.Point(72, 100), "電話 ０３-１２３４-５６７８")
        cands = find_pii_candidates(doc)
        annots = [c for c in cands if c.get("source") == "annotation"]
        self.assertEqual([c["text"] for c in annots], ["03-1234-5678"])
        res = apply_pii_redactions(doc, annots)
        self.assertGreaterEqual(res.get("annotations_deleted", 0), 1)
        self.assertIsNone(page.first_annot)


if __name__ == "__main__":
    unittest.main()
