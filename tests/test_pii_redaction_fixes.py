# -*- coding: utf-8 -*-
"""監査（2026-12-22、U3 多機能版）の指摘に対する再現・回帰テスト。

各テストは修正前は失敗し、修正後は通ることを意図している。
- 墨消しが画像を消さない（致命的）
- 墨消しが線画を消さない（高）
- 保存後に Undo すると個人情報が復旧する（中）
- CSV 式インジェクション（中）
- メタデータ・添付ファイル・注釈が墨消し対象外（中）
- 検出漏れ（マイナンバーの区切り表記、ハイフンなし固定電話、離れた口座番号）（中）
"""
import csv
import io
import os
import tempfile
import unicodedata
import unittest

import fitz

from core.accounting_tools import (
    apply_pii_redactions,
    compute_my_number_check_digit,
    find_pii_candidates,
    voucher_rows_to_csv,
)

def norm(text):
    return unicodedata.normalize("NFKC", text).replace("\xa0", " ")

def _valid_my_number():
    """検査用数字が正しい12桁のマイナンバーを1つ作る。"""
    base = "12345678901"
    return base + str(compute_my_number_check_digit(base))

def _black_pixmap(w=200, h=80):
    """黒い帯を含む白い画像（スキャンしたレシートの電話番号の代わり）。"""
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, w, h))
    pix.clear_with(255)
    for x in range(10, w - 10):
        for y in range(10, 30):
            pix.set_pixel(x, y, (0, 0, 0))
    return pix

def _count_nonwhite(pix, rect):
    """pixmap の矩形範囲内の非白ピクセル数を数える。"""
    n = 0
    for y in range(int(rect.y0), int(rect.y1)):
        for x in range(int(rect.x0), int(rect.x1)):
            if pix.pixel(x, y) != (255, 255, 255):
                n += 1
    return n


def make_doc_with_image_and_lines():
    """電話番号の文字＋電話番号入りの画像＋線画2本（1本は墨消し範囲を横切る）。

    監査の再現条件：墨消し後も get_images() が1件、非白ピクセルが残存し、
    get_drawings() が3件（元の線2本＋白塗り rect）だった。
    """
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "電話番号 03-1234-5678", fontsize=12, fontname="japan")
    page.insert_image(fitz.Rect(72, 150, 272, 230), pixmap=_black_pixmap())
    shape = page.new_shape()
    # 墨消し対象の文字の矩形を横切る線（電話番号の行に重なる）
    shape.draw_line(fitz.Point(60, 95), fitz.Point(300, 105))
    shape.finish(color=(0, 0, 0), width=1)
    # 墨消し範囲から離れた線（残ってよい）
    shape.draw_line(fitz.Point(72, 400), fitz.Point(300, 400))
    shape.finish(color=(0, 0, 0), width=1)
    shape.commit()
    return doc

def make_doc_with_lines(lines, pages=1):
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page(width=595, height=842)
        y = 80
        for line in lines:
            page.insert_text((72, y), line, fontsize=12, fontname="japan")
            y += 22
    return doc

class TestRedactionRemovesImageAndLineArt(unittest.TestCase):
    def test_image_pixels_inside_rect_are_removed(self):
        """墨消し範囲内の画像の画素は消え、範囲外の画像は残ること
        （統合で PIXELS を採用。REMOVE だと重なる画像全体が消えるため）。"""
        doc = make_doc_with_image_and_lines()
        page = doc[0]
        self.assertEqual(len(page.get_images()), 1)
        cands = find_pii_candidates(doc)
        phone = [c for c in cands if c["kind"] == "phone"]
        self.assertEqual(len(phone), 1)
        # 文字の墨消しに加え、画像に重なる矩形も墨消しする
        selections = list(phone)
        selections.append({"page": 1, "rects": [fitz.Rect(72, 150, 272, 230)]})
        res = apply_pii_redactions(doc, selections)
        self.assertGreaterEqual(res["redacted"], 2)
        self.assertNotIn("03-1234-5678", norm(page.get_text("text")))
        # 画像の XObject 自体は残る（PIXELS の仕様）が、墨消し範囲内の
        # 画素は白くなっていること。範囲外の画像は残ること。
        pix = page.get_pixmap(dpi=72)
        self.assertEqual(_count_nonwhite(pix, fitz.Rect(72, 150, 272, 230)), 0)

    def test_line_art_touched_is_removed(self):
        """墨消し範囲に触れる線画は消え、離れた線画は残ること。"""
        doc = make_doc_with_image_and_lines()
        page = doc[0]
        self.assertEqual(len(page.get_drawings()), 2)
        cands = find_pii_candidates(doc)
        phone = [c for c in cands if c["kind"] == "phone"]
        apply_pii_redactions(doc, phone)
        drawings = page.get_drawings()
        rects = [tuple(round(v, 1) for v in d["rect"]) for d in drawings]
        # 横切る線 (60,95)-(300,105) は消えていること
        self.assertNotIn((60.0, 95.0, 300.0, 105.0), rects)
        # 離れた線 (72,400)-(300,400) は残っていること
        self.assertIn((72.0, 400.0, 300.0, 400.0), rects)

class TestCsvFormulaInjection(unittest.TestCase):
    def test_formula_like_cells_are_escaped(self):
        rows = [{
            "file": "=HYPERLINK(\"http://example.invalid\")",
            "date": "2026-11-10",
            "vendor": "=cmd|' /C calc'!A0",
            "amount": 12345,
            "invoice_no": "+2+2",
            "note": "@evil",
        }]
        text = voucher_rows_to_csv(rows)
        parsed = list(csv.reader(io.StringIO(text)))
        row = parsed[1]
        self.assertEqual(row[0], "'=HYPERLINK(\"http://example.invalid\")")
        self.assertEqual(row[2], "'=cmd|' /C calc'!A0")
        self.assertEqual(row[4], "'+2+2")
        self.assertEqual(row[5], "'@evil")

    def test_minus_leading_cell_is_escaped(self):
        rows = [{"file": "a.pdf", "date": "", "vendor": "-2+3",
                 "amount": None, "invoice_no": "", "note": ""}]
        parsed = list(csv.reader(io.StringIO(voucher_rows_to_csv(rows))))
        self.assertEqual(parsed[1][2], "'-2+3")

    def test_normal_cells_unchanged(self):
        rows = [{"file": "a.pdf", "date": "2026-11-10",
                 "vendor": "株式会社きなこ商事", "amount": 12345,
                 "invoice_no": "T8700110005901", "note": "要確認"}]
        parsed = list(csv.reader(io.StringIO(voucher_rows_to_csv(rows))))
        self.assertEqual(parsed[1], ["a.pdf", "2026-11-10", "株式会社きなこ商事",
                                     "12345", "T8700110005901", "要確認"])

class TestPiiDetectionGaps(unittest.TestCase):
    def test_my_number_with_separators(self):
        """マイナンバーの区切り表記（スペース・ハイフン）を検出すること。"""
        number = _valid_my_number()
        grouped = f"{number[0:4]} {number[4:8]} {number[8:12]}"
        hyphenated = f"{number[0:4]}-{number[4:8]}-{number[8:12]}"
        for text in (f"マイナンバー {grouped}", f"マイナンバー {hyphenated}",
                     f"個人番号 {grouped}"):
            doc = make_doc_with_lines([text])
            cands = find_pii_candidates(doc)
            found = [c for c in cands if c["kind"] == "my_number"]
            self.assertEqual(len(found), 1, msg=text)
            self.assertTrue(found[0]["rects"], msg=text)

    def test_plain_landline_phone(self):
        """ハイフンなし固定電話（03 + 8桁など）を検出すること。"""
        doc = make_doc_with_lines(["電話 0312345678 まで", "連絡先 0521234567"])
        cands = find_pii_candidates(doc)
        phones = [c["text"] for c in cands if c["kind"] == "phone"]
        self.assertIn("0312345678", phones)
        self.assertIn("0521234567", phones)

    def test_bank_account_label_far_from_digits(self):
        """ラベルと数字が離れた口座番号（別行など）を検出すること。"""
        doc = make_doc_with_lines(["口座番号", "普通 1234567"])
        cands = find_pii_candidates(doc)
        found = [c for c in cands if c["kind"] == "bank_account"]
        self.assertEqual([c["text"] for c in found], ["1234567"])
        self.assertTrue(found[0]["rects"])

        doc2 = make_doc_with_lines(["口座番号：", "1234567"])
        cands2 = find_pii_candidates(doc2)
        found2 = [c for c in cands2 if c["kind"] == "bank_account"]
        self.assertEqual([c["text"] for c in found2], ["1234567"])

class TestPiiMetadataAnnotationAttachment(unittest.TestCase):
    def test_metadata_is_scanned(self):
        """著者・件名のメタデータ中の個人情報も候補になること。"""
        doc = make_doc_with_lines(["本文には何もありません"])
        doc.set_metadata({"author": "山田太郎 03-1234-5678",
                          "subject": "連絡先 tanaka@example.co.jp"})
        cands = find_pii_candidates(doc)
        meta = [c for c in cands if c.get("source") == "metadata"]
        self.assertEqual({c["text"] for c in meta},
                         {"03-1234-5678", "tanaka@example.co.jp"})
        self.assertEqual({c["meta_key"] for c in meta}, {"author", "subject"})

    def test_metadata_is_redacted(self):
        """メタデータの個人情報を消すと保存されるメタデータからも消えること。"""
        doc = make_doc_with_lines(["本文には何もありません"])
        doc.set_metadata({"author": "山田太郎 03-1234-5678",
                          "subject": "連絡先 tanaka@example.co.jp"})
        cands = find_pii_candidates(doc)
        meta = [c for c in cands if c.get("source") == "metadata"]
        res = apply_pii_redactions(doc, meta)
        self.assertGreaterEqual(res.get("metadata_cleaned", 0), 2)
        self.assertNotIn("03-1234-5678", doc.metadata.get("author", ""))
        self.assertNotIn("tanaka@example.co.jp", doc.metadata.get("subject", ""))

    def test_annotation_is_scanned_and_deleted(self):
        """テキスト注釈の中の個人情報も候補になり、墨消しで注釈が消えること。"""
        doc = make_doc_with_lines(["本文には何もありません"])
        page = doc[0]
        page.add_text_annot(fitz.Point(72, 100), "電話 03-1234-5678")
        cands = find_pii_candidates(doc)
        annots = [c for c in cands if c.get("source") == "annotation"]
        self.assertEqual([c["text"] for c in annots], ["03-1234-5678"])
        res = apply_pii_redactions(doc, annots)
        self.assertGreaterEqual(res.get("annotations_deleted", 0), 1)
        self.assertIsNone(page.first_annot)

    def test_attachment_is_scanned_and_deleted(self):
        """添付ファイルの名前・中身の個人情報も候補になり、墨消しで添付が消えること。"""
        doc = make_doc_with_lines(["本文には何もありません"])
        doc.embfile_add("memo.txt", b"phone 03-1234-5678")
        cands = find_pii_candidates(doc)
        atts = [c for c in cands if c.get("source") == "attachment"]
        self.assertEqual([c["text"] for c in atts], ["03-1234-5678"])
        res = apply_pii_redactions(doc, atts)
        self.assertGreaterEqual(res.get("attachments_deleted", 0), 1)
        self.assertEqual(doc.embfile_names(), [])

    def test_save_safely_keeps_cleaned_metadata(self):
        """メタデータ墨消し後に save_safely で保存すると、保存先にも残らないこと。"""
        from core.pdf_engine import PDFDocumentManager

        doc = make_doc_with_lines(["本文には何もありません"])
        doc.set_metadata({"author": "山田太郎 03-1234-5678"})
        cands = find_pii_candidates(doc)
        meta = [c for c in cands if c.get("source") == "metadata"]
        apply_pii_redactions(doc, meta)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out.pdf")
            _, err = PDFDocumentManager.save_safely(doc, {}, out, None)
            self.assertIsNone(err)
            saved = fitz.open(out)
            try:
                self.assertNotIn("03-1234-5678", saved.metadata.get("author", ""))
            finally:
                saved.close()

if __name__ == "__main__":
    unittest.main()
