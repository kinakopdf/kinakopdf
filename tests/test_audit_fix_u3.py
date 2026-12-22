# -*- coding: utf-8 -*-
"""監査 U3（多機能版 feature/trial-multi）の指摘に対する修正の回帰テスト。

対象（2026-12-22 監査）:
  1. 【致命的】墨消しが画像を消さない
  2. 【高】墨消しが線画を消さない
  3. 【中】保存後に Undo すると個人情報が復旧する
  4. 【中】CSV式インジェクション
  5. 【中】メタデータ・添付ファイル・注釈が未走査・未墨消し
  6. 【中】検出漏れ（マイナンバーの区切り表記、ハイフンなし固定電話、
     ラベルと数字が離れた口座番号）

Quick R1 再監査（2026-12-22）の指摘に対する追加修正の回帰テスト:
  1a. SMask 付き画像の墨消し（再現しなかったが回帰テストを追加）
  1b. ページ単位の try/except と errors 報告
  3. 文書情報・添付ファイルの墨消しの Undo/Redo（RedactDocInfoCommand）
  5. save_safely での添付ファイル保持
  6. 検出漏れ対策による新たな誤検出（否定ラベル方式）
"""
import os
import tempfile
import unittest

import fitz

from core.accounting_tools import (
    apply_pii_redactions,
    compute_my_number_check_digit,
    find_pii_candidates,
    text_contains_pii,
    voucher_rows_to_csv,
)
from core.commands import HistoryManager, RedactDocInfoCommand
from core.pdf_engine import PDFDocumentManager


def _make_image_doc():
    """電話番号テキスト＋赤ベタ画像（墨消し範囲内）＋青ベタ画像（範囲外）
    ＋線画3本（範囲に触れる・範囲外・範囲内の短い線）の PDF を作る。"""
    doc = fitz.open()
    page = doc.new_page(width=400, height=400)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100))
    pix.set_rect(pix.irect, (200, 0, 0))  # 赤ベタ
    page.insert_image(fitz.Rect(20, 20, 120, 120), pixmap=pix)
    pix2 = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100))
    pix2.set_rect(pix2.irect, (0, 0, 200))  # 青ベタ
    page.insert_image(fitz.Rect(250, 250, 350, 350), pixmap=pix2)
    page.insert_text((30, 60), "090-1234-5678", fontsize=14)
    page.draw_line(fitz.Point(10, 100), fitz.Point(200, 100), color=(0, 0, 0), width=2)
    page.draw_line(fitz.Point(10, 300), fitz.Point(200, 300), color=(0, 0, 0), width=2)
    page.draw_line(fitz.Point(30, 50), fitz.Point(60, 50), color=(0, 0, 0), width=2)
    return doc


def _count_nonwhite(pix, rect):
    n = 0
    for y in range(int(rect.y0), int(rect.y1)):
        for x in range(int(rect.x0), int(rect.x1)):
            if pix.pixel(x, y) != (255, 255, 255):
                n += 1
    return n


def _valid_my_number():
    base = "12345678901"
    return base + str(compute_my_number_check_digit(base))


class TestRedactionRemovesImageAndLineArt(unittest.TestCase):
    def test_image_pixels_inside_rect_are_removed(self):
        # 監査 1：墨消し後、範囲内の画像の画素が残らないこと。
        doc = _make_image_doc()
        cands = find_pii_candidates(doc)
        phones = [c for c in cands if c["kind"] == "phone"]
        self.assertEqual(len(phones), 1)
        rect = phones[0]["rects"][0]
        res = apply_pii_redactions(doc, phones)
        self.assertEqual(res["redacted"], 1)
        page = doc[0]
        self.assertNotIn("090", page.get_text())
        pix = page.get_pixmap(dpi=72)
        self.assertEqual(_count_nonwhite(pix, rect), 0)
        # 範囲外の画像（青ベタ）は残ること。PIXELS は範囲内の画素だけを消す。
        self.assertGreater(
            _count_nonwhite(pix, fitz.Rect(250, 250, 350, 350)), 0)
        doc.close()

    def test_touched_line_art_removed_untouched_kept(self):
        # 監査 2：範囲に触れる線画は消え、触れない線画は残ること。
        doc = _make_image_doc()
        cands = find_pii_candidates(doc)
        phones = [c for c in cands if c["kind"] == "phone"]
        apply_pii_redactions(doc, phones)
        drawings = doc[0].get_drawings()
        # 残るのは範囲外の線2本＋墨消しの白塗り rect のみ。
        # 範囲内の短い線（30,50)-(60,50) が消えていること。
        rects = [tuple(d["rect"]) for d in drawings]
        self.assertNotIn((30.0, 50.0, 60.0, 50.0), rects)
        self.assertIn((10.0, 100.0, 200.0, 100.0), rects)
        self.assertIn((10.0, 300.0, 200.0, 300.0), rects)
        doc.close()


class TestCsvFormulaInjection(unittest.TestCase):
    def test_dangerous_cells_are_neutralized(self):
        # 監査 4：= + - @ で始まるセルが ' 付きで無害化されること。
        import csv as _csv
        import io as _io
        rows = [{
            "file": "=HYPERLINK(\"http://evil.example\", \"click\")",
            "date": "2026-01-01",
            "vendor": "@evil",
            "amount": 100,
            "invoice_no": "+2+2",
            "note": "=cmd|' /C calc'!A0",
        }, {
            "file": "  =2+2",
            "date": "",
            "vendor": "-ABC",
            "amount": None,
            "invoice_no": "T1234567890123",
            "note": "普通の備考",
        }]
        csv_text = voucher_rows_to_csv(rows)
        parsed = list(_csv.reader(_io.StringIO(csv_text)))
        self.assertEqual(parsed[0],
                         ["ファイル名", "日付", "取引先", "金額", "インボイス番号", "備考"])
        row1 = parsed[1]
        self.assertEqual(row1[0], "'=HYPERLINK(\"http://evil.example\", \"click\")")
        self.assertEqual(row1[2], "'@evil")
        self.assertEqual(row1[3], "100")
        self.assertEqual(row1[4], "'+2+2")
        self.assertEqual(row1[5], "'=cmd|' /C calc'!A0")
        row2 = parsed[2]
        # 先頭の空白の後に = が来る場合も無害化されること。
        # 空白自体は残し、先頭に ' を付ける（内容を変えない統合方針）。
        self.assertEqual(row2[0], "'  =2+2")
        self.assertEqual(row2[2], "'-ABC")
        self.assertEqual(row2[5], "普通の備考")

    def test_safe_cells_unchanged(self):
        rows = [{"file": "receipt.pdf", "date": "2026-01-01",
                 "vendor": "株式会社きなこ商事", "amount": 12345,
                 "invoice_no": "", "note": ""}]
        csv_text = voucher_rows_to_csv(rows)
        self.assertIn("receipt.pdf", csv_text)
        self.assertIn("株式会社きなこ商事", csv_text)
        self.assertNotIn("'receipt.pdf", csv_text)

    def test_pipe_and_percent_leading_cells_are_neutralized(self):
        # 統合で採用した和集合：| と % で始まるセルも無害化されること。
        import csv as _csv
        import io as _io
        rows = [{"file": "|calc", "date": "", "vendor": "%2f",
                 "amount": None, "invoice_no": "  |x", "note": "\t%y"}]
        parsed = list(_csv.reader(_io.StringIO(voucher_rows_to_csv(rows))))
        row = parsed[1]
        self.assertEqual(row[0], "'|calc")
        self.assertEqual(row[1], "")
        self.assertEqual(row[2], "'%2f")
        # 先頭の空白・タブの後に | % が来る場合も無害化され、空白は残ること。
        self.assertEqual(row[4], "'  |x")
        self.assertEqual(row[5], "'\t%y")


class TestMetadataAnnotationAttachment(unittest.TestCase):
    def _make_doc(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((50, 50), "hello", fontsize=12)
        doc.set_metadata({
            "title": "領収書",
            "author": "Taro 090-1234-5678",
            "subject": "Call 03-1234-5678",
            "keywords": "none",
        })
        page.add_text_annot((100, 100), "my phone is 090-1111-2222")
        doc.embfile_add("secret-090-1234-5678.txt", b"phone 090-9999-8888 inside")
        doc.embfile_add("normal.txt", b"nothing here")
        return doc

    def test_metadata_phone_detected(self):
        # 監査 5：作成者・件名の電話番号が検出されること。
        doc = self._make_doc()
        cands = find_pii_candidates(doc)
        meta = [c for c in cands if c["source"] == "metadata"]
        texts = [c["text"] for c in meta]
        self.assertIn("090-1234-5678", texts)
        self.assertIn("03-1234-5678", texts)
        self.assertTrue(all(c["page"] == 0 for c in meta))
        self.assertTrue(all(c["rects"] == [] for c in meta))
        doc.close()

    def test_annotation_phone_detected_and_removed(self):
        # 監査 5：テキスト注釈の電話番号が検出され、墨消しで注釈ごと消えること。
        doc = self._make_doc()
        cands = find_pii_candidates(doc)
        annot_cands = [c for c in cands if c["source"] == "annotation"]
        self.assertEqual([c["text"] for c in annot_cands], ["090-1111-2222"])
        self.assertTrue(annot_cands[0]["rects"])
        res = apply_pii_redactions(doc, annot_cands)
        self.assertEqual(res["annotations_deleted"], 1)
        annots = list(doc[0].annots() or [])
        self.assertEqual(annots, [])
        doc.close()

    def test_attachment_phone_detected(self):
        # 監査 5：添付ファイル名・中身の電話番号が検出されること。
        doc = self._make_doc()
        cands = find_pii_candidates(doc)
        att = [c for c in cands if c["source"] == "attachment"]
        texts = [c["text"] for c in att]
        self.assertIn("090-1234-5678", texts)  # ファイル名
        self.assertIn("090-9999-8888", texts)  # 中身
        self.assertTrue(all(c["page"] == 0 for c in att))
        doc.close()

    def test_save_safely_strips_pii_metadata(self):
        # 監査 5：保存後、個人情報を含むメタデータ項目が除去されること。
        # 個人情報を含まない項目（タイトル）は残ること。
        doc = self._make_doc()
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src.pdf")
            out = os.path.join(tmp, "out.pdf")
            doc.save(src)
            doc.close()
            src_doc = fitz.open(src)
            _active, err = PDFDocumentManager.save_safely(
                src_doc, {}, out, src)
            self.assertIsNone(err)
            src_doc.close()
            saved = fitz.open(out)
            try:
                self.assertEqual(saved.metadata.get("title"), "領収書")
                self.assertFalse(text_contains_pii(saved.metadata.get("author") or ""))
                self.assertFalse(text_contains_pii(saved.metadata.get("subject") or ""))
                self.assertNotIn("090", saved.metadata.get("author") or "")
                self.assertNotIn("03-1234", saved.metadata.get("subject") or "")
                # 統合で採用した部分除去：個人情報でない部分は残ること。
                self.assertIn("Taro", saved.metadata.get("author") or "")
                self.assertIn("Call", saved.metadata.get("subject") or "")
                # 添付ファイルは保存時に残ること（Quick R1 指摘【5】の修正）。
                # 個人情報を含む添付も、墨消しで削除されるまでは
                # 保存で消えない（削除は墨消し操作の役目）。
                self.assertEqual(saved.embfile_count(), 2)
                self.assertEqual(set(saved.embfile_names()),
                                 {"secret-090-1234-5678.txt", "normal.txt"})
                self.assertEqual(saved.embfile_get("normal.txt"),
                                 b"nothing here")
            finally:
                saved.close()

    def test_save_safely_does_not_resurrect_deleted_attachment(self):
        # Quick R1 指摘【5】：墨消しで削除した添付ファイルは、
        # 保存時に復元対象にならないこと（source_doc に無いため）。
        doc = self._make_doc()
        cands = find_pii_candidates(doc)
        att = [c for c in cands if c["source"] == "attachment"]
        res = apply_pii_redactions(doc, att)
        self.assertEqual(res["attachments_deleted"], 1)
        self.assertEqual(doc.embfile_names(), ["normal.txt"])
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src.pdf")
            out = os.path.join(tmp, "out.pdf")
            doc.save(src)
            doc.close()
            src_doc = fitz.open(src)
            _active, err = PDFDocumentManager.save_safely(
                src_doc, {}, out, src)
            self.assertIsNone(err)
            src_doc.close()
            saved = fitz.open(out)
            try:
                self.assertEqual(saved.embfile_names(), ["normal.txt"])
            finally:
                saved.close()

    def test_save_safely_keeps_clean_metadata(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((50, 50), "hello", fontsize=12)
        doc.set_metadata({"title": "領収書", "author": "Taro Yamada",
                          "subject": "2026年分"})
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src.pdf")
            out = os.path.join(tmp, "out.pdf")
            doc.save(src)
            doc.close()
            src_doc = fitz.open(src)
            _active, err = PDFDocumentManager.save_safely(
                src_doc, {}, out, src)
            self.assertIsNone(err)
            src_doc.close()
            saved = fitz.open(out)
            try:
                self.assertEqual(saved.metadata.get("author"), "Taro Yamada")
                self.assertEqual(saved.metadata.get("subject"), "2026年分")
            finally:
                saved.close()


class TestDetectionGaps(unittest.TestCase):
    def _doc_with_text(self, text):
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 80), text, fontsize=12, fontname="japan")
        return doc

    def _texts_by_kind(self, doc, kind):
        cands = find_pii_candidates(doc)
        doc.close()
        return [c["text"] for c in cands if c["kind"] == kind]

    def test_my_number_with_spaces(self):
        # 監査 6：スペース区切りのマイナンバーを検出すること。
        num = _valid_my_number()
        spaced = f"{num[0:4]} {num[4:8]} {num[8:12]}"
        doc = self._doc_with_text(f"マイナンバー {spaced} です")
        self.assertIn(spaced, self._texts_by_kind(doc, "my_number"))

    def test_my_number_with_hyphens(self):
        # 監査 6：ハイフン区切りのマイナンバーを検出すること。
        num = _valid_my_number()
        hyphenated = f"{num[0:4]}-{num[4:8]}-{num[8:12]}"
        doc = self._doc_with_text(f"個人番号 {hyphenated} です")
        self.assertIn(hyphenated, self._texts_by_kind(doc, "my_number"))

    def test_my_number_separated_rects_found(self):
        # 区切り表記の候補に墨消し用の矩形があること。
        num = _valid_my_number()
        spaced = f"{num[0:4]} {num[4:8]} {num[8:12]}"
        doc = self._doc_with_text(f"マイナンバー {spaced} です")
        cands = [c for c in find_pii_candidates(doc) if c["kind"] == "my_number"]
        self.assertTrue(cands)
        self.assertTrue(cands[0]["rects"])
        res = apply_pii_redactions(doc, cands)
        self.assertEqual(res["redacted"], 1)
        self.assertNotIn(num[0:4], doc[0].get_text())
        doc.close()

    def test_landline_without_hyphen(self):
        # 監査 6：ハイフンなし固定電話（10桁）を検出すること。
        doc = self._doc_with_text("電話 0312345678 まで")
        self.assertIn("0312345678", self._texts_by_kind(doc, "phone"))

    def test_landline_like_numbers_not_overflagged(self):
        # 0始まりでない10桁や、11桁以上の数字の一部は電話番号としないこと。
        doc = self._doc_with_text("注文番号 1234567890 です")
        self.assertEqual(self._texts_by_kind(doc, "phone"), [])

    def test_bank_account_label_separated(self):
        # 監査 6：ラベルと数字が離れた口座番号を検出すること。
        doc = self._doc_with_text("口座番号 普通預金 1234567 です")
        self.assertIn("1234567", self._texts_by_kind(doc, "bank_account"))

    def test_bank_account_label_on_previous_line(self):
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 80), "口座番号", fontsize=12, fontname="japan")
        page.insert_text((72, 102), "1234567", fontsize=12, fontname="japan")
        self.assertIn("1234567", self._texts_by_kind(doc, "bank_account"))

    def test_bank_account_label_far_with_long_branch_name(self):
        # 統合で採用した窓60文字：ラベルの41〜60文字後に数字があっても検出すること。
        # 支店名などが間に入る場合。origin の窓40では届かない距離。
        # （1行がページ幅で切れて数字が落ちないよう、幅の広いページを使う）
        filler = "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをん"
        doc = fitz.open()
        page = doc.new_page(width=1200, height=842)
        page.insert_text((72, 80), f"口座番号 {filler}1234567 です",
                         fontsize=12, fontname="japan")
        self.assertIn("1234567", self._texts_by_kind(doc, "bank_account"))

    def test_bare_7digit_still_not_flagged(self):
        # 従来の誤検出防止：ラベルのない7桁は口座番号としないこと。
        doc = self._doc_with_text("金額 1234567円 です")
        self.assertEqual(self._texts_by_kind(doc, "bank_account"), [])

    def test_bank_account_reception_number_not_flagged(self):
        # Quick R1 指摘【6】(a)：「口座のご案内」＋受付番号の7桁は
        # 口座番号としないこと（検証担当の再現ケース）。
        doc = self._doc_with_text("口座のご案内です。受付番号は1234567です")
        self.assertEqual(self._texts_by_kind(doc, "bank_account"), [])

    def test_bank_account_order_number_not_flagged(self):
        # Quick R1 指摘【6】(a)：口座の案内文中の注文番号の7桁も
        # 口座番号としないこと。
        doc = self._doc_with_text(
            "口座の残高照会はこちら。注文番号 7654321 をお伝えください")
        self.assertEqual(self._texts_by_kind(doc, "bank_account"), [])

    def test_bank_account_number_far_outside_window_not_flagged(self):
        # 窓（60文字）の外の7桁は拾わないこと（検証担当の再現ケース）。
        # （1行がページ幅で切れて数字が落ちないよう、幅の広いページを使う）
        doc = fitz.open()
        page = doc.new_page(width=1200, height=842)
        page.insert_text((72, 80), "口座" + "あ" * 61 + "1234567",
                         fontsize=12, fontname="japan")
        self.assertEqual(self._texts_by_kind(doc, "bank_account"), [])

    def test_phone_reception_number_not_flagged(self):
        # Quick R1 指摘【6】(b)：受付番号の0始まり10桁は
        # 電話番号としないこと（検証担当の再現ケース）。
        doc = self._doc_with_text("受付番号 0123456789")
        self.assertEqual(self._texts_by_kind(doc, "phone"), [])

    def test_phone_product_number_not_flagged(self):
        # Quick R1 指摘【6】(b)：品番の0始まり10桁は電話番号としないこと。
        doc = self._doc_with_text("品番 0123456789 の商品です")
        self.assertEqual(self._texts_by_kind(doc, "phone"), [])

    def test_phone_reception_number_with_particle_not_flagged(self):
        # 「受付番号は0123456789です」のように助詞を挟む場合も除外すること。
        doc = self._doc_with_text("受付番号は0123456789です")
        self.assertEqual(self._texts_by_kind(doc, "phone"), [])

    def test_phone_mobile_with_label_still_detected(self):
        # 対照：連絡先の携帯番号は従来どおり検出すること。
        doc = self._doc_with_text("連絡先 09012345678 まで")
        self.assertIn("09012345678", self._texts_by_kind(doc, "phone"))


class TestNegativeLabelFalseNegatives(unittest.TestCase):
    """Quick R1b 指摘【5】の回帰テスト：否定ラベル方式による見逃しの是正。

    「受付番号 0123456789」のような誤検出を避けつつ、否定ラベルの
    直後の本物の電話番号・口座番号を見逃さないこと。両立のしかたは
    core/accounting_tools.py の否定ラベルまわりの注記を参照。
    """
    def _doc_with_text(self, text):
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 80), text, fontsize=12, fontname="japan")
        return doc

    def _texts_by_kind(self, doc, kind):
        cands = find_pii_candidates(doc)
        doc.close()
        return [c["text"] for c in cands if c["kind"] == kind]

    def test_landline_after_reception_label_detected(self):
        # Quick R1b 項目5の見逃し例そのもの：受付番号の直後の本物の
        # 固定電話 0312345678 を検出すること。
        doc = self._doc_with_text(
            "受付番号は0312345678です。本当の電話はこちら")
        self.assertIn("0312345678", self._texts_by_kind(doc, "phone"))

    def test_hyphen_phone_after_reception_label_detected(self):
        # ハイフン付き電話は、否定ラベルが前にあっても候補に残すこと。
        doc = self._doc_with_text("受付番号は03-1234-5678です")
        self.assertIn("03-1234-5678", self._texts_by_kind(doc, "phone"))

    def test_mobile_after_reception_label_detected(self):
        # 携帯は、否定ラベルが前にあっても候補に残すこと。
        doc = self._doc_with_text("受付番号は09012345678です")
        self.assertIn("09012345678", self._texts_by_kind(doc, "phone"))

    def test_dummy_numbers_after_label_still_excluded(self):
        # 0123456789（昇順）・9876543210（降順）・0000000000（ゾロ目）の
        # ようなダミーらしい並びは、否定ラベルの直後では除外し続けること。
        for num in ("0123456789", "9876543210", "0000000000"):
            doc = self._doc_with_text(f"受付番号 {num}")
            self.assertEqual(self._texts_by_kind(doc, "phone"), [],
                             msg=f"dummy number {num} should be excluded")

    def test_non_dummy_plain_number_after_label_detected(self):
        # ダミーらしい並びでない平文10桁は、否定ラベルの直後でも
        # 候補に残すこと（見逃しより誤検出を許す設計。ユーザーが
        # 一覧で確認除外できる）。
        doc = self._doc_with_text("受付番号は0312345679です")
        self.assertIn("0312345679", self._texts_by_kind(doc, "phone"))

    def test_bank_account_chain_after_reception_number(self):
        # 口座の連鎖見逃し：口座ラベルが1つだけで、窓内の最初の7桁が
        # 受付番号でも、後ろの本物の口座番号を拾うこと。
        doc = self._doc_with_text(
            "口座のご案内です。受付番号は1234567です。お振込先は7654321です")
        self.assertIn("7654321", self._texts_by_kind(doc, "bank_account"))

    def test_bank_account_reception_number_far_label_still_excluded(self):
        # 受付番号と数字の間に言葉が入る場合も、従来どおり除外すること
        # （7桁が1つの場合は窓全体を見る従来の動きを保つ）。
        doc = self._doc_with_text(
            "口座のご案内です。受付番号は、確認のため1234567です")
        self.assertEqual(self._texts_by_kind(doc, "bank_account"), [])

    def test_safety_net_follows_same_logic(self):
        # 保存時の安全網（text_contains_pii）も同じ判定を使うこと。
        # 本物の番号は安全網でも拾い、ダミーらしい番号は拾わない。
        self.assertTrue(text_contains_pii("受付番号は0312345678です"))
        self.assertTrue(text_contains_pii("受付番号は03-1234-5678です"))
        self.assertFalse(text_contains_pii("受付番号 0123456789"))


if __name__ == "__main__":
    unittest.main()


class TestSmaskImageRedaction(unittest.TestCase):
    """Quick R1 指摘【1a】の回帰テスト：SMask 付き画像の墨消し。

    検証では再現しなかった（RGBA PNG の墨消しは正しく白塗りされる）が、
    抽出画像の画素まで確認するテストを追加し、将来の退行を防ぐ。
    検証スクリプト exp_a_smask.py と同じ作り（左半分が不透明・右半分が
    半透明の赤ベタ RGBA PNG）で、左半分だけを墨消しする。
    """

    def _make_rgba_png(self, width=200, height=100):
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, width, height), 1)
        for y in range(height):
            for x in range(width):
                alpha = 255 if x < width // 2 else 128
                pix.set_pixel(x, y, (255, 0, 0, alpha))
        return pix.tobytes("png")

    def test_smask_image_pixels_inside_rect_are_removed(self):
        doc = fitz.open()
        page = doc.new_page(width=400, height=300)
        page.insert_image(fitz.Rect(50, 50, 250, 150),
                          stream=self._make_rgba_png())
        # SMask が付いていることを確認（RGBA PNG は RGB + SMask で入る）。
        images = page.get_images(full=True)
        self.assertEqual(len(images), 1)
        self.assertNotEqual(images[0][1], 0)
        res = apply_pii_redactions(
            doc, [{"source": "page", "page": 1,
                   "rects": [fitz.Rect(50, 50, 150, 150)]}])
        self.assertEqual(res["redacted"], 1)
        self.assertEqual(res["errors"], [])
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "redacted.pdf")
            doc.save(out, garbage=4, deflate=True, clean=True)
            doc.close()
            saved = fitz.open(out)
            try:
                page = saved[0]
                # (A) 描画結果：墨消しした左半分は白、右半分は赤系が残る。
                rend = page.get_pixmap(dpi=72)
                self.assertEqual(rend.pixel(100, 100), (255, 255, 255))
                self.assertNotEqual(rend.pixel(200, 100), (255, 255, 255))
                # (B) 抽出画像の画素：白塗りで覆われただけでは漏れるため、
                # 元画像の左半分の画素自体が白になっていることを確認する。
                xref, smask = page.get_images(full=True)[0][:2]
                base = fitz.Pixmap(saved, xref)
                for x in (5, 50, 95):
                    self.assertEqual(tuple(base.pixel(x, 50))[:3],
                                     (255, 255, 255))
                for x in (105, 150, 195):
                    # 右半分は赤が残ること。墨消し時の再エンコードで
                    # 255 が 251 のようにわずかにずれることがあるため、
                    # 赤成分が十分大きいことで判定する。
                    r, g, b = tuple(base.pixel(x, 50))[:3]
                    self.assertGreaterEqual(r, 250)
                    self.assertEqual((g, b), (0, 0))
                if smask:
                    mask = fitz.Pixmap(saved, smask)
                    combo = fitz.Pixmap(base, mask)
                    for x in (5, 50, 95):
                        self.assertEqual(tuple(combo.pixel(x, 50))[:3],
                                         (255, 255, 255))
            finally:
                saved.close()


class TestPageRedactionErrors(unittest.TestCase):
    """Quick R1 指摘【1b】の回帰テスト：ページ単位の失敗と errors 報告。

    2ページ目だけ apply_redactions が失敗する場合、1ページ目は
    墨消しされ、2ページ目は errors に記録され、後続ページが
    未処理のまま放置されないこと。未適用の墨消し注釈が残らないこと。
    """

    def test_failed_page_recorded_and_other_pages_continue(self):
        doc = fitz.open()
        for _ in range(2):
            page = doc.new_page(width=400, height=400)
            page.insert_text((50, 50), "090-1234-5678", fontsize=12)
        cands = find_pii_candidates(doc)
        phones = [c for c in cands if c["kind"] == "phone"]
        self.assertEqual(len(phones), 2)
        orig_apply = fitz.Page.apply_redactions

        def failing_apply(self, *args, **kwargs):
            if self.number == 1:
                raise ValueError("simulated failure")
            return orig_apply(self, *args, **kwargs)

        import unittest.mock as mock
        with mock.patch.object(fitz.Page, "apply_redactions",
                               failing_apply):
            res = apply_pii_redactions(doc, phones)
        self.assertEqual(res["redacted"], 1)
        self.assertEqual(res["pages"], 1)
        self.assertEqual(res["errors"],
                         [{"page": 2, "error": "simulated failure"}])
        # 1ページ目は墨消し済み、2ページ目は手つかず。
        self.assertNotIn("090", doc[0].get_text())
        self.assertIn("090-1234-5678", doc[1].get_text())
        # 2ページ目に未適用の墨消し注釈が残っていないこと。
        self.assertEqual(list(doc[1].annots() or []), [])
        doc.close()

    def test_successful_redaction_reports_no_errors(self):
        doc = _make_image_doc()
        cands = find_pii_candidates(doc)
        phones = [c for c in cands if c["kind"] == "phone"]
        res = apply_pii_redactions(doc, phones)
        self.assertEqual(res["errors"], [])
        doc.close()


class TestRedactDocInfoUndo(unittest.TestCase):
    """Quick R1 指摘【3】の回帰テスト：文書情報・添付ファイルの墨消しの
    Undo/Redo（RedactDocInfoCommand）。

    Mock の viewer と HistoryManager を使い、UI なしで履歴の動きを確認する。
    """

    def _make_viewer(self, doc):
        import unittest.mock as mock
        viewer = mock.Mock()
        viewer.current_pdf = doc
        viewer.current_page_idx = 0
        return viewer

    def test_metadata_and_attachment_redaction_is_undoable(self):
        doc = TestMetadataAnnotationAttachment()._make_doc()
        cands = find_pii_candidates(doc)
        doc_sels = [c for c in cands
                    if c.get("source") in ("metadata", "attachment")]
        self.assertTrue(doc_sels)
        viewer = self._make_viewer(doc)
        hist = HistoryManager()
        cmd = RedactDocInfoCommand(doc, doc_sels)
        cmd.redo(viewer)
        hist.push(cmd)
        # 墨消し後：作成者の電話番号は消え、PII 添付は削除される。
        self.assertNotIn("090", doc.metadata.get("author") or "")
        self.assertEqual(doc.embfile_names(), ["normal.txt"])
        self.assertEqual(cmd.result["metadata_cleaned"], 2)
        self.assertEqual(cmd.result["attachments_deleted"], 1)
        # Undo：元の文書情報と添付ファイルが戻る。
        hist.undo(viewer)
        self.assertEqual(doc.metadata.get("author"), "Taro 090-1234-5678")
        self.assertEqual(doc.metadata.get("subject"), "Call 03-1234-5678")
        self.assertEqual(set(doc.embfile_names()),
                         {"secret-090-1234-5678.txt", "normal.txt"})
        self.assertEqual(doc.embfile_get("secret-090-1234-5678.txt"),
                         b"phone 090-9999-8888 inside")
        # Redo：もう一度墨消しされる。
        hist.redo(viewer)
        self.assertNotIn("090", doc.metadata.get("author") or "")
        self.assertEqual(doc.embfile_names(), ["normal.txt"])
        doc.close()

    def test_irreversible_command_discarded_after_save(self):
        # 保存後は Undo で個人情報が復旧しないよう、履歴から破棄されること。
        doc = TestMetadataAnnotationAttachment()._make_doc()
        cands = find_pii_candidates(doc)
        doc_sels = [c for c in cands
                    if c.get("source") in ("metadata", "attachment")]
        viewer = self._make_viewer(doc)
        hist = HistoryManager()
        cmd = RedactDocInfoCommand(doc, doc_sels)
        cmd.redo(viewer)
        hist.push(cmd)
        self.assertEqual(len(hist.undo_stack), 1)
        hist.discard_irreversible_after_save()
        self.assertEqual(len(hist.undo_stack), 0)
        # 破棄後の Undo は何もしない（個人情報は戻らない）。
        hist.undo(viewer)
        self.assertNotIn("090", doc.metadata.get("author") or "")
        self.assertEqual(doc.embfile_names(), ["normal.txt"])
        doc.close()


class TestUndoRedoButtonSync(unittest.TestCase):
    """Undo/Redo ボタンの有効/無効が履歴と連動すること（統合で追加）。

    保存後の復旧防止そのものは origin 側の discard_irreversible_after_save
    で行い、ボタン表示はローカル側の _sync_undo_redo_actions が担う。
    """

    def _make_window(self):
        from PyQt6.QtWidgets import QApplication
        from ui.main_window import MainWindow

        self._qt_app = QApplication.instance() or QApplication([])
        return MainWindow()

    def test_buttons_follow_history_after_save(self):
        import unittest.mock as mock
        from core.trial_tools import apply_stamp_to_doc

        win = self._make_window()
        try:
            # 起動直後は履歴が空なので両方とも無効（ローカル側の再検証で
            # 見つかった表示のずれの回帰テスト）。
            self.assertFalse(win.act_undo.isEnabled())
            self.assertFalse(win.act_redo.isEnabled())
            doc = fitz.open()
            page = doc.new_page(width=595, height=842)
            page.insert_text((72, 80), "電話 03-1234-5678 まで",
                             fontsize=12, fontname="japan")
            win.viewer.load_pdf(doc, 0, fit_view=False)
            cands = find_pii_candidates(win.viewer.current_pdf)
            phone = [c for c in cands if c["kind"] == "phone"]
            self.assertEqual(len(phone), 1)
            win._trial_apply_to_pages(
                [0], lambda tmp: apply_pii_redactions(tmp, phone),
                irreversible_after_save=True)
            # 墨消し後は Undo できる
            self.assertTrue(win.act_undo.isEnabled())
            with tempfile.TemporaryDirectory() as tmp:
                out = os.path.join(tmp, "saved.pdf")
                with mock.patch("ui.main_window.QMessageBox"):
                    win.save_to_path(out)
            # 保存直後は墨消ししか履歴がないので両方とも無効
            self.assertFalse(win.act_undo.isEnabled())
            self.assertFalse(win.act_redo.isEnabled())
            # 保存後の新規編集は Undo できる
            win._trial_apply_to_pages(
                [0],
                lambda tmp: apply_stamp_to_doc(
                    tmp, 1, "stamp", fitz.Rect(20, 60, 80, 90), text="済"),
            )
            self.assertTrue(win.act_undo.isEnabled())
        finally:
            win.viewer.history.mark_saved()
            win.close()
