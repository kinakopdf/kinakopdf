# -*- coding: utf-8 -*-
"""縁取り付き文字（Tr != 0）の線幅修復テスト。

Antenna House 系ドライバは見出しを「2 Tr（塗り＋縁取り）」で描き、線幅は
BT の外で設定する。MuPDF の apply_redactions が描画命令を組み直すと
その線幅が化けて見出しが太字のように見えるため、組み直し前後で線幅を
記録・復元する仕組み（core.pdf_engine の _capture/_repair）を検証する。
"""
import sys
import unittest
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _THIS_DIR.parent if (_THIS_DIR.name == "tests" or not (_THIS_DIR / "core").is_dir()) else _THIS_DIR
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

import fitz

from core.pdf_engine import (
    PDFDocumentManager,
    _collect_stroked_text_blocks,
)


def _dark_pixels(page, clip, dpi=150):
    import numpy as np
    pix = page.get_pixmap(dpi=dpi, clip=clip)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    gray = img[:, :, 0].astype(int)
    return int((gray < 128).sum())


def _make_stroked_doc():
    """見出しが 0.2 w + 2 Tr で描かれた、ドライバ出力風のPDFを作る。"""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.draw_line(fitz.Point(40, 30), fitz.Point(550, 30), width=4)
    page.insert_text(fitz.Point(50, 80), "HEADING", fontsize=20)
    page.insert_text(fitz.Point(50, 140), "DELETE_ME", fontsize=12)
    page.insert_text(fitz.Point(50, 200), "KEEP", fontsize=12)
    xrefs = page.get_contents()
    data = b"".join(doc.xref_stream(x) for x in xrefs)
    old = b"BT\n1 0 0 1 50 762 Tm\n/helv 20 Tf"
    assert old in data
    data = data.replace(old, b"0.2 w\nBT\n1 0 0 1 50 762 Tm\n/helv 20 Tf 2 Tr", 1)
    doc.update_stream(xrefs[0], data)
    for x in xrefs[1:]:
        doc.update_stream(x, b"")
    return doc, page


class TestCollectStrokedBlocks(unittest.TestCase):
    def test_collects_only_stroked_blocks_with_effective_width(self):
        stream = (
            b"q 0.2183 w BT /F1 10.919 Tf 1 0 0 1 0 0 Tm 2 Tr "
            b"67.325 567.24 Td [<0BE7>] TJ ET Q\n"
            b"BT /F0 12 Tf 0 Tr (plain) Tj ET\n"
            b"q 5 w BT /F1 18 Tf 2 Tr 10 20 Td [<1234>] TJ ET Q\n"
            b"BT /F0 9 Tf (no tr here) Tj ET\n"
        )
        blocks = _collect_stroked_text_blocks(stream)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]["font"], "F1")
        self.assertAlmostEqual(blocks[0]["size"], 10.919)
        self.assertAlmostEqual(blocks[0]["width"], 0.2183)
        self.assertEqual(blocks[0]["pos"], (67.325, 567.24))
        self.assertAlmostEqual(blocks[1]["width"], 5.0)
        self.assertEqual(blocks[1]["pos"], (10.0, 20.0))

    def test_width_set_inside_block_is_used(self):
        stream = b"BT /F1 10 Tf 0.5 w 2 Tr (x) Tj ET"
        blocks = _collect_stroked_text_blocks(stream)
        self.assertEqual(len(blocks), 1)
        self.assertAlmostEqual(blocks[0]["width"], 0.5)


def _make_flat_leak_doc():
    """平坦なストリームで、見出しの直後に線幅指定なしの太罫線があるPDF。

    ドライバ出力風に q ... Q で囲まず、1本のストリームに直書きする。
    罫線1（4 w）→ 見出し（0.2 w + 2 Tr）→ 罫線2（w 指定なし）→
    DELETE_ME → KEEP の順。罫線2は、見出しの前で設定された 4 の
    線幅を引き継いで描かれるのが正しい。
    """
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text(fitz.Point(50, 80), "HEADING", fontsize=20)
    page.insert_text(fitz.Point(50, 140), "DELETE_ME", fontsize=12)
    page.insert_text(fitz.Point(50, 240), "KEEP", fontsize=12)
    xrefs = page.get_contents()
    # 見出しだけを q ... Q で囲む。こうすると罫線2の線幅は、見出しの
    # 0.2 ではなく、その前で設定された 4 が正しい（元PDFの時点で
    # 罫線2は 4 で描かれている）。
    original = (
        b"4 w 40 812 m 550 812 l S\n"
        b"q 0.2 w BT /helv 20 Tf 1 0 0 1 50 762 Tm 2 Tr (HEADING) Tj ET Q\n"
        b"40 642 m 550 642 l S\n"
        b"BT /helv 12 Tf 1 0 0 1 50 702 Tm (DELETE_ME) Tj ET\n"
        b"BT /helv 12 Tf 1 0 0 1 50 602 Tm (KEEP) Tj ET\n"
    )
    doc.update_stream(xrefs[0], original)
    for x in xrefs[1:]:
        doc.update_stream(x, b"")
    return doc, page


class TestStrokedWidthRepairIntegration(unittest.TestCase):
    def test_delete_preserves_heading_stroke_width(self):
        doc, page = _make_stroked_doc()
        try:
            clip = fitz.Rect(40, 55, 220, 95)
            before_dark = _dark_pixels(page, clip)
            rect = page.search_for("DELETE_ME")[0]
            PDFDocumentManager.apply_text_only_redactions_to_page(page, [rect])

            text = page.get_text()
            self.assertNotIn("DELETE_ME", text)
            self.assertIn("HEADING", text)
            self.assertIn("KEEP", text)

            data = b"".join(doc.xref_stream(x) for x in page.get_contents())
            blocks = _collect_stroked_text_blocks(data)
            self.assertEqual(len(blocks), 1)
            self.assertAlmostEqual(blocks[0]["width"], 0.2)

            after_dark = _dark_pixels(page, clip)
            self.assertLessEqual(after_dark, before_dark * 1.05)
        finally:
            doc.close()

    def test_plain_pdf_unaffected(self):
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        try:
            page.insert_text(fitz.Point(50, 80), "HEADING", fontsize=20)
            page.insert_text(fitz.Point(50, 140), "DELETE_ME", fontsize=12)
            rect = page.search_for("DELETE_ME")[0]
            PDFDocumentManager.apply_text_only_redactions_to_page(page, [rect])
            text = page.get_text()
            self.assertNotIn("DELETE_ME", text)
            self.assertIn("HEADING", text)
        finally:
            doc.close()

    def test_repair_does_not_leak_width_to_following_rule(self):
        """BT...ET の直後に線幅指定なしで描かれる太罫線の幅が保たれること。

        q ... Q で囲まれていない縁取り文字ブロックの直後で、罫線が
        w を指定せずに描かれる場合、修復で BT 先頭へ挿入した線幅
        （0.2）が ET の後まで残って罫線が細く化けてはならない。
        罫線の幅は、BT の前に設定されていた 4 のまま保たれること。

        組み直し後のストリームは指示書のモデル（0.2 w が落ちた形）で
        与え、_capture/_repair を直接検証する。
        """
        from core.pdf_engine import (
            _capture_stroked_text_blocks,
            _repair_stroked_text_widths,
        )

        doc, page = _make_flat_leak_doc()
        try:
            before_blocks = _capture_stroked_text_blocks(page)
            self.assertEqual(len(before_blocks), 1)
            self.assertAlmostEqual(before_blocks[0]["width"], 0.2)

            # 組み直し後のストリーム：0.2 w が落ち、BT...ET は
            # q ... Q で囲まれていない形
            xrefs = page.get_contents()
            rebuilt = (
                b"q 4 w 40 812 m 550 812 l S "
                b"BT/helv 20 Tf 2 Tr 50 762 TD (HEADING)Tj ET "
                b"40 642 m 550 642 l S "
                b"BT/helv 12 Tf 50 602 TD (KEEP)Tj ET Q"
            )
            doc.update_stream(xrefs[0], rebuilt)
            for x in xrefs[1:]:
                doc.update_stream(x, b"")
            _repair_stroked_text_widths(page, before_blocks)

            # 見出しの線幅は 0.2 のまま
            data = b"\n".join(doc.xref_stream(x) for x in page.get_contents())
            blocks = _collect_stroked_text_blocks(data)
            self.assertEqual(len(blocks), 1)
            self.assertAlmostEqual(blocks[0]["width"], 0.2)

            # BT の前で設定されていた太罫線（4 w）と同じ太さで
            # 後続の罫線が描かれていること
            rule1 = _dark_pixels(page, fitz.Rect(40, 25, 550, 35))
            rule2 = _dark_pixels(page, fitz.Rect(40, 195, 550, 205))
            self.assertGreater(rule2, rule1 * 0.8)
        finally:
            doc.close()

    def test_repair_preserves_following_rule_end_to_end(self):
        """実際の削除の流れでも後続の罫線が太いままになること。

        見出しは q ... Q で囲まれているため、罫線2の線幅は元PDFの
        時点で 4 であり、削除と修復の後も 4 のままでなければならない。
        """
        doc, page = _make_flat_leak_doc()
        try:
            rect = page.search_for("DELETE_ME")[0]
            PDFDocumentManager.apply_text_only_redactions_to_page(page, [rect])
            self.assertNotIn("DELETE_ME", page.get_text())
            self.assertIn("HEADING", page.get_text())

            rule1 = _dark_pixels(page, fitz.Rect(40, 25, 550, 35))
            rule2 = _dark_pixels(page, fitz.Rect(40, 195, 550, 205))
            self.assertGreater(rule2, rule1 * 0.8)
        finally:
            doc.close()

    def test_repair_keeps_intentional_width_after_block(self):
        """ET 直後に意図的に指定された細い線幅を上書きしないこと。

        見出し（BT ... ET）の直後に、次の細い罫線のために 0.5 w が
        指定されているPDFでは、修復で挿入する復元値（4 w）がその
        0.5 w を上書きしてはならない。ET 直後へ復元を入れる形なら、
        後続の 0.5 w が勝って細い罫線のままになる。
        """
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        try:
            page.insert_text(fitz.Point(50, 80), "HEADING", fontsize=20)
            page.insert_text(fitz.Point(50, 140), "DELETE_ME", fontsize=12)
            page.insert_text(fitz.Point(50, 240), "KEEP", fontsize=12)
            xrefs = page.get_contents()
            original = (
                b"4 w 40 812 m 550 812 l S\n"
                b"0.2 w BT /helv 20 Tf 1 0 0 1 50 762 Tm 2 Tr (HEADING) Tj ET\n"
                b"0.5 w 40 642 m 550 642 l S\n"
                b"BT /helv 12 Tf 1 0 0 1 50 702 Tm (DELETE_ME) Tj ET\n"
                b"BT /helv 12 Tf 1 0 0 1 50 602 Tm (KEEP) Tj ET\n"
            )
            doc.update_stream(xrefs[0], original)
            for x in xrefs[1:]:
                doc.update_stream(x, b"")

            rect = page.search_for("DELETE_ME")[0]
            PDFDocumentManager.apply_text_only_redactions_to_page(page, [rect])
            self.assertNotIn("DELETE_ME", page.get_text())
            self.assertIn("HEADING", page.get_text())

            # 罫線1（4 w）に比べて、罫線2（0.5 w）は細いままであること
            rule1 = _dark_pixels(page, fitz.Rect(40, 25, 550, 35))
            rule2 = _dark_pixels(page, fitz.Rect(40, 195, 550, 205))
            self.assertLess(rule2, rule1 * 0.3)
        finally:
            doc.close()


if __name__ == "__main__":
    unittest.main()
