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
                # 添付ファイルは保存時に除去されること。
                self.assertEqual(saved.embfile_count(), 0)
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


if __name__ == "__main__":
    unittest.main()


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
