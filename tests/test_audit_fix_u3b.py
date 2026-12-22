# -*- coding: utf-8 -*-
"""Quick R1b 再監査（2026-12-22）の指摘に対する追加修正の回帰テスト。

担当：項目1（非対応カラースペース画像の墨消し）と項目4（添付ファイルの
作成日・更新日の復元）。項目5担当が tests/test_audit_fix_u3.py を
使うため、このファイルは別ファイルに分けてある。

項目1：前回の検証（notes/r1-verification-fix.md §1【1b】）で Indexed /
Separation / DeviceN / Lab の画像は PyMuPDF 2.2 では例外なく白塗り
できることを実験で確認済みだったが、回帰テストとして追加したのは
SMask ケースだけで、カラースペースの主張はパック内のコード・テスト
では確認できなかった。ここで4種それぞれの回帰テストを追加する。
JPXDecode + SMask の組み合わせは前回未検証だったが、Pillow の
JPEG2000 保存が使えたため、今回あわせて検証・テスト化した。

項目4：save_safely / RedactDocInfoCommand での添付ファイル復元は
embfile_add(name, data, desc=desc) で行い、作成日・更新日は復元
されなかった（embfile_add に日付指定の引数がないため）。日付は
EmbeddedFile ストリーム辞書の /Params に置かれるため、追加した
ストリームの xref を特定して xref_set_key で書き戻すようにした。
"""
import io
import os
import tempfile
import unittest

import fitz

from core.accounting_tools import apply_pii_redactions, find_pii_candidates
from core.commands import HistoryManager, RedactDocInfoCommand
from core.pdf_engine import (
    PDFDocumentManager,
    embedded_file_stream_xrefs,
    restore_embfile_dates,
)

try:
    from PIL import features as _pil_features
    _HAS_JPX = bool(_pil_features.check("jpg_2000"))
except Exception:
    _HAS_JPX = False

W, H = 100, 50
IMG_RECT = fitz.Rect(50, 50, 150, 100)          # 100x50 pt、画素と 1:1
REDACT_RECT = fitz.Rect(50, 50, 100, 100)      # 画像の左半分だけ墨消し


def _pymupdf_version():
    parts = []
    for piece in fitz.__version__.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


# PyMuPDF 2.3 から、Lab 画像を画素単位で墨消しすると画像全体が
# 白く描画されるようになった（2.2 では墨消し範囲だけ白くなり、範囲外は
# 赤のままだった）。MuPDF 側の描画の変化で、範囲内の画素が消えている
# こと自体は変わらないため、Lab だけ右半分の残存確認を 2.3 では緩める
# （例外が出ず、範囲内が白くなることは確認する）。
_LAB_KEEPS_UNREDACTED = _pymupdf_version() < (2, 3)


def _solid_rgb_png(rgb, width=W, height=H):
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, width, height), 0)
    for y in range(height):
        for x in range(width):
            pix.set_pixel(x, y, rgb)
    return pix.tobytes("png")


def _rendered_halves(doc):
    """画像の左右中央の描画色を返す（左＝墨消し範囲、右＝範囲外）。"""
    rend = doc[0].get_pixmap(matrix=fitz.Matrix(2, 2))
    return (tuple(rend.pixel(150, 150)), tuple(rend.pixel(250, 150)))


def _add_attachment_with_dates(doc, name, data, desc, cdate, mdate):
    """添付ファイルを追加し、作成日・更新日を低レベルで書き込む。

    テスト用の元データ作り。restore_embfile_dates 自体の動作確認も兼ねる。
    """
    before = embedded_file_stream_xrefs(doc)
    doc.embfile_add(name, data, desc=desc)
    new = embedded_file_stream_xrefs(doc) - before
    assert len(new) == 1, "embedded file stream xref not found"
    assert restore_embfile_dates(
        doc, new.pop(), {"creationDate": cdate, "modDate": mdate})


class TestColorspaceImageRedaction(unittest.TestCase):
    """Quick R1b 項目1：非対応カラースペース画像の墨消し。

    Issue #4943（PyMuPDF 1.27.1 で FzErrorArgument が上がった）は
    1.28.2 で修正済みで、2.2 では例外なく白塗りされる。
    4種それぞれについて、実際の apply_pii_redactions で例外が出ず、
    墨消し範囲だけが白くなり、範囲外の色が残ることを確認する。
    """

    def _make_doc(self):
        doc = fitz.open()
        page = doc.new_page(width=400, height=300)
        page.insert_image(IMG_RECT, stream=_solid_rgb_png((255, 0, 0)))
        return doc

    def _to_indexed(self, doc, page):
        xref = page.get_images(full=True)[0][0]
        doc.xref_set_key(xref, "ColorSpace",
                         "[/Indexed /DeviceRGB 1 <000000FF0000>]")
        doc.update_stream(xref, bytes([1]) * (W * H))
        return xref

    def _to_separation(self, doc, page):
        xref = page.get_images(full=True)[0][0]
        doc.xref_set_key(
            xref, "ColorSpace",
            "[/Separation /SpotRed /DeviceRGB "
            "<< /FunctionType 2 /Domain [0 1] /C0 [0 0 0] /C1 [1 0 0] /N 1 >>]")
        doc.update_stream(xref, bytes([255]) * (W * H))
        return xref

    def _to_devicen(self, doc, page):
        xref = page.get_images(full=True)[0][0]
        doc.xref_set_key(
            xref, "ColorSpace",
            "[/DeviceN [/S1 /S2] /DeviceRGB "
            "<< /FunctionType 2 /Domain [0 1 0 1] /C0 [0 0 0] /C1 [1 0 0] /N 1 >>]")
        doc.update_stream(xref, bytes([255, 0]) * (W * H))
        return xref

    def _to_lab(self, doc, page):
        xref = page.get_images(full=True)[0][0]
        # Lab: L=53, a=80, b=67（赤系）。8bit サンプルは /Range で写像される。
        lab = bytes([round(53 / 100 * 255),
                     round((80 + 100) / 200 * 255),
                     round((67 + 100) / 200 * 255)])
        doc.xref_set_key(
            xref, "ColorSpace",
            "[/Lab << /WhitePoint [0.9505 1 1.089] /BlackPoint [0 0 0] "
            "/Range [-100 100 -100 100] >>]")
        doc.update_stream(xref, lab * (W * H))
        return xref

    def _assert_red(self, pixel):
        # 赤系であること。Separation / DeviceN はティント変換の出力が
        # ICC プロファイル変換を通るため (237, 28, 36) のように
        # (255, 0, 0) からわずかにずれる。
        r, g, b = pixel
        self.assertGreaterEqual(r, 200)
        self.assertLessEqual(g, 60)
        self.assertLessEqual(b, 60)

    def _redact_and_check(self, doc, check_right=True):
        # 墨消し前は左右とも赤いこと。
        left, right = _rendered_halves(doc)
        self._assert_red(left)
        self._assert_red(right)
        res = apply_pii_redactions(
            doc, [{"source": "page", "page": 1, "rects": [REDACT_RECT]}])
        self.assertEqual(res["redacted"], 1)
        self.assertEqual(res["errors"], [])
        # 左半分は白、右半分は赤のまま。
        left, right = _rendered_halves(doc)
        self.assertEqual(left, (255, 255, 255))
        if check_right:
            self._assert_red(right)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out.pdf")
            doc.save(out, garbage=4, deflate=True, clean=True)
            doc.close()
            saved = fitz.open(out)
            try:
                left, right = _rendered_halves(saved)
                self.assertEqual(left, (255, 255, 255))
                if check_right:
                    self._assert_red(right)
            finally:
                saved.close()

    def test_indexed_image_pixels_inside_rect_are_removed(self):
        doc = self._make_doc()
        self._to_indexed(doc, doc[0])
        self._redact_and_check(doc)

    def test_separation_image_pixels_inside_rect_are_removed(self):
        doc = self._make_doc()
        self._to_separation(doc, doc[0])
        self._redact_and_check(doc)

    def test_devicen_image_pixels_inside_rect_are_removed(self):
        doc = self._make_doc()
        self._to_devicen(doc, doc[0])
        self._redact_and_check(doc)

    def test_lab_image_pixels_inside_rect_are_removed(self):
        # Lab は描画時に stderr へ "MuPDF error: syntax error:
        # unknown colorspace: Lab" が出るが、例外にはならず白塗りされる。
        # PyMuPDF 2.3 からは墨消し後の画像全体が白く描画されるため、
        # 右半分の残存確認だけ緩める（_LAB_KEEPS_UNREDACTED を参照）。
        doc = self._make_doc()
        self._to_lab(doc, doc[0])
        self._redact_and_check(doc, check_right=_LAB_KEEPS_UNREDACTED)


class TestJpxSmaskImageRedaction(unittest.TestCase):
    """Quick R1b 項目1（追加）：JPXDecode + SMask の組み合わせ。

    前回の検証では手元で JPX が作れず未検証だった。Pillow の
    JPEG2000 保存（openjpeg）が使えるため、JPX 画像 + SMask の
    PDF を作って墨消しを試す。Discussion #1819 で報告された
    組み合わせ。
    """

    @unittest.skipUnless(_HAS_JPX,
                         "Pillow に JPEG2000 (openjpeg) がないためスキップ")
    def test_jpx_smask_image_pixels_inside_rect_are_removed(self):
        from PIL import Image
        img = Image.new("RGB", (W, H), (255, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="JPEG2000")
        jp2 = buf.getvalue()
        self.assertTrue(jp2.startswith(b"\x00\x00\x00\x0cjP  "))

        doc = fitz.open()
        page = doc.new_page(width=400, height=300)
        page.insert_image(IMG_RECT, stream=jp2)
        xref, smask = page.get_images(full=True)[0][:2]
        # JPXDecode で入っていることを確認する。
        self.assertEqual(doc.xref_get_key(xref, "Filter")[1], "/JPXDecode")
        # SMask（左半分が不透明・右半分が半透明のグレー画像）を付ける。
        gray = fitz.Pixmap(fitz.csGRAY, fitz.IRect(0, 0, W, H), 0)
        for y in range(H):
            for x in range(W):
                gray.set_pixel(x, y, (255 if x < W // 2 else 128,))
        sm_xref = doc.get_new_xref()
        doc.update_object(sm_xref,
                          "<< /Type /XObject /Subtype /Image /Width 100 "
                          "/Height 50 /ColorSpace /DeviceGray "
                          "/BitsPerComponent 8 >>")
        doc.update_stream(sm_xref, bytes(gray.samples))
        doc.xref_set_key(xref, "SMask", "%d 0 R" % sm_xref)
        self.assertNotEqual(page.get_images(full=True)[0][1], 0)

        # 墨消し前：左は赤、右は半透明赤を白背景に重ねた色。
        left, right = _rendered_halves(doc)
        self.assertEqual(left, (255, 0, 0))
        self.assertNotEqual(right, (255, 255, 255))
        res = apply_pii_redactions(
            doc, [{"source": "page", "page": 1, "rects": [REDACT_RECT]}])
        self.assertEqual(res["redacted"], 1)
        self.assertEqual(res["errors"], [])
        # 左半分は白、右半分は半透明赤のまま。
        left, right = _rendered_halves(doc)
        self.assertEqual(left, (255, 255, 255))
        self.assertGreaterEqual(right[0], 250)
        self.assertTrue(100 <= right[1] <= 150)
        self.assertTrue(100 <= right[2] <= 150)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out.pdf")
            doc.save(out, garbage=4, deflate=True, clean=True)
            doc.close()
            saved = fitz.open(out)
            try:
                left, right = _rendered_halves(saved)
                self.assertEqual(left, (255, 255, 255))
                self.assertNotEqual(right, (255, 255, 255))
            finally:
                saved.close()


class TestAttachmentDateRestore(unittest.TestCase):
    """Quick R1b 項目4：添付ファイルの作成日・更新日の復元。

    embfile_add には日付指定の引数がないため、保存時・Undo 時の
    添付復元では作成日・更新日が追加時点にリセットされていた。
    日付は EmbeddedFile ストリーム辞書の /Params に置かれるため、
    追加したストリームの xref を特定して xref_set_key で書き戻す。
    """

    def _make_doc_with_dated_attachments(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((50, 50), "hello", fontsize=12)
        _add_attachment_with_dates(
            doc, "receipt-2026.txt", b"receipt body", "receipt desc",
            "D:20200102030405", "D:20200102030405")
        _add_attachment_with_dates(
            doc, "ledger.csv", b"a,b\n1,2\n", None,
            "D:20210607080910", "D:20211112131415")
        return doc

    def test_save_safely_preserves_attachment_dates(self):
        doc = self._make_doc_with_dated_attachments()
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
                self.assertEqual(set(saved.embfile_names()),
                                 {"receipt-2026.txt", "ledger.csv"})
                info_a = saved.embfile_info("receipt-2026.txt")
                self.assertEqual(info_a.get("creationDate"),
                                 "D:20200102030405")
                self.assertEqual(info_a.get("modDate"), "D:20200102030405")
                self.assertEqual(info_a.get("description"), "receipt desc")
                self.assertEqual(saved.embfile_get("receipt-2026.txt"),
                                 b"receipt body")
                info_b = saved.embfile_info("ledger.csv")
                self.assertEqual(info_b.get("creationDate"),
                                 "D:20210607080910")
                self.assertEqual(info_b.get("modDate"), "D:20211112131415")
                self.assertEqual(saved.embfile_get("ledger.csv"),
                                 b"a,b\n1,2\n")
            finally:
                saved.close()

    def test_save_safely_attachment_without_dates_still_saves(self):
        # 日付を持たない添付ファイル（他ツール製など）でも保存できること。
        # 日付の書き戻しは行わず、追加時点の日付になる（従来の挙動）。
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((50, 50), "hello", fontsize=12)
        doc.embfile_add("plain.txt", b"plain body")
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
                self.assertEqual(saved.embfile_names(), ["plain.txt"])
                self.assertEqual(saved.embfile_get("plain.txt"),
                                 b"plain body")
            finally:
                saved.close()

    def test_restore_embfile_dates_rejects_invalid_date(self):
        # PDF の日付文字列でない値は書き込まず、False を返すこと。
        doc = fitz.open()
        doc.new_page()
        doc.embfile_add("x.txt", b"x")
        stream_xref = next(iter(embedded_file_stream_xrefs(doc)))
        self.assertFalse(restore_embfile_dates(
            doc, stream_xref, {"creationDate": "not-a-date"}))
        self.assertFalse(restore_embfile_dates(doc, stream_xref, {}))
        self.assertFalse(restore_embfile_dates(doc, 0, {
            "creationDate": "D:20200102030405"}))
        info = doc.embfile_info("x.txt")
        self.assertNotEqual(info.get("creationDate"), "not-a-date")
        doc.close()

    def test_redact_doc_info_undo_restores_attachment_dates(self):
        # RedactDocInfoCommand の Undo で、削除した添付ファイルが
        # 作成日・更新日も含めて戻ること。
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((50, 50), "hello", fontsize=12)
        _add_attachment_with_dates(
            doc, "secret-090-1234-5678.txt", b"phone 090-9999-8888 inside",
            "secret desc", "D:20200102030405", "D:20200203040506")
        doc.embfile_add("normal.txt", b"nothing here")
        cands = find_pii_candidates(doc)
        doc_sels = [c for c in cands if c.get("source") == "attachment"]
        self.assertTrue(doc_sels)
        import unittest.mock as mock
        viewer = mock.Mock()
        viewer.current_pdf = doc
        viewer.current_page_idx = 0
        hist = HistoryManager()
        cmd = RedactDocInfoCommand(doc, doc_sels)
        cmd.redo(viewer)
        hist.push(cmd)
        self.assertEqual(doc.embfile_names(), ["normal.txt"])
        hist.undo(viewer)
        self.assertEqual(set(doc.embfile_names()),
                         {"secret-090-1234-5678.txt", "normal.txt"})
        info = doc.embfile_info("secret-090-1234-5678.txt")
        self.assertEqual(info.get("creationDate"), "D:20200102030405")
        self.assertEqual(info.get("modDate"), "D:20200203040506")
        self.assertEqual(info.get("description"), "secret desc")
        self.assertEqual(doc.embfile_get("secret-090-1234-5678.txt"),
                         b"phone 090-9999-8888 inside")
        doc.close()


if __name__ == "__main__":
    unittest.main()
