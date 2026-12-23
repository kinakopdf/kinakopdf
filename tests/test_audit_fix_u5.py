# -*- coding: utf-8 -*-
"""監査 U5（main スクロール表示の検索ハイライト全件描画）の修正に対する
回帰テスト。

中核の修正（可視ページ分だけ描く）は tests/test_scroll_cover.py の
test_scroll_search_highlights_limited_to_visible_pages /
test_scroll_search_highlights_follow_scroll で確認済み。
ここではそれに加えて、次の2点を確かめる。

1. 画面外のヒットへ移動したとき、そのヒットが描かれること
   （描画を絞っても「次へ／前へ」の移動先は描かれる）。
2. 中心が cropbox の辺上にちょうど載るヒットは旧挙動どおり除外される
   こと（数値化の際に両閉区間になった不具合の回帰テスト）。

なお main 版にあるゼロ除算ガード・Space+左ドラッグのパン・
マーカー開始のテストは、スクロール表示のマーカー機能
（0054979 の機能追加、監査の直しではない）に依存するため、
この版には入れていない。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fitz
from test_scroll_cover import _make_many_hits_doc


class TestAuditFixU5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])
        from ui.pdf_viewer import PDFViewer

        cls._viewer_cls = PDFViewer

    def setUp(self):
        self.doc = fitz.open()
        page = self.doc.new_page(width=595, height=842)
        page.insert_text((40, 60), "page 1", fontsize=16)
        self.viewer = self._viewer_cls()
        self.viewer.resize(800, 600)
        self.viewer.show()
        self.viewer.load_pdf(self.doc, 0, fit_view=False)
        self._app.processEvents()

    def tearDown(self):
        if not self.doc.is_closed:
            self.doc.close()
        self.viewer.close()
        self._app.processEvents()

    def test_go_to_offscreen_search_result_draws_target(self):
        # 20ページ×200件のヒットで、画面外（19ページ目）のヒットへ移動する。
        doc = _make_many_hits_doc(pages=20, per_page=200)
        try:
            self.viewer.load_pdf(doc, 0, fit_view=False)
            self._app.processEvents()
            self.viewer.set_scroll_mode(True)
            self._app.processEvents()
            count = self.viewer.perform_text_search("test")
            self.assertEqual(count, 4000)
            self._app.processEvents()

            # 19ページ目の先頭ヒット（通し番号 19*200=3800）へ移動する。
            self.viewer.go_to_search_result(3800)
            self._app.processEvents()
            self.assertTrue(self.viewer.scroll_mode)
            self.assertEqual(self.viewer.current_search_idx, 3800)
            self.assertEqual(self.viewer.current_page_idx, 19)

            group = self.viewer.search_highlight_group
            self.assertIsNotNone(group)
            children = group.childItems()
            # 描画は可視範囲分に絞られる（全件 4000 件ではない）。
            self.assertLess(len(children), 1000)
            self.assertGreater(len(children), 0)
            # 移動先のヒット（19ページ目）が描かれていること。
            target = self.viewer.search_results[3800]
            target_rect = self.viewer._scroll_scene_rect_for_raw_rect(
                target["page_idx"], target["raw_rect"]
            )
            self.assertIsNotNone(target_rect)
            target_center = target_rect.center()
            drawn_centers = [
                item.sceneBoundingRect().center() for item in children
            ]
            self.assertTrue(
                any(
                    (c - target_center).manhattanLength() < 8.0
                    for c in drawn_centers
                ),
                "移動先のヒットが描かれていない",
            )
            # 総件数表示の元になる件数は 4000 件のまま変わらないこと。
            self.assertEqual(len(self.viewer.search_results), 4000)
        finally:
            doc.close()

    def _make_cropbox_edge_doc(self):
        # 中心が cropbox の辺上にちょうど載るヒットを作る文書。
        # 't' を fontsize 500 で置くと bbox の幅がちょうど 139 になる。
        # x=200 に置いた文字の bbox は (200, 162.5, 339, 849.5) で、
        # 中心 x は 200 + 139/2 = 269.5、中心 y は
        # (162.5 + 849.5)/2 = 506.0 と正確に一致する（float32 でも
        # 丸められない値）。x=50 の文字は対照の「内側のヒット」。
        doc = fitz.open()
        page = doc.new_page(width=595, height=1000)
        page.insert_text((50, 600), "t", fontsize=500)
        page.insert_text((200, 700), "t", fontsize=500)
        return doc, page

    def _edge_char_center(self, page):
        # 境界の文字（bbox の x0 が 200 のもの）の中心を rawdict から読む。
        # 構成が崩れて中心がずれていたら、件数の食い違いと取り違えない
        # ようここで落とす。
        for block in page.get_text("rawdict").get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    for ch in span.get("chars", []):
                        bbox = ch.get("bbox", (0, 0, 0, 0))
                        if bbox[0] == 200.0:
                            return (
                                (bbox[0] + bbox[2]) / 2.0,
                                (bbox[1] + bbox[3]) / 2.0,
                            )
        self.fail("境界の文字が見つからない")

    def test_search_hit_center_on_cropbox_x1_edge_excluded(self):
        # 中心が cropbox の x1 辺上にちょうど載るヒットは、旧コード
        # （effective_crop.contains(center)、半開区間）と同じく
        # 除外されること。origin の数値化では両閉区間（<=）になって
        # おり、このヒットが新たに 1 件含まれるようになっていた。
        doc, page = self._make_cropbox_edge_doc()
        try:
            cx, _cy = self._edge_char_center(page)
            self.assertEqual(cx, 269.5)
            page.set_cropbox(fitz.Rect(0, 0, 269.5, 1000))
            self.assertEqual(page.cropbox.x1, 269.5)
            self.viewer.load_pdf(doc, 0, fit_view=False)
            self._app.processEvents()
            results = self.viewer._collect_search_matches("t")
            self.assertEqual(len(results), 1)
            # 残るのは内側のヒットだけ。
            self.assertLess(results[0]["raw_rect"][0], 100.0)
        finally:
            doc.close()

    def test_search_hit_center_on_cropbox_y1_edge_excluded(self):
        # 同じことを y1 辺で確かめる。中心 y が cropbox の y1 辺上に
        # ちょうど載るヒットも、旧挙動どおり除外されること。
        doc, page = self._make_cropbox_edge_doc()
        try:
            _cx, cy = self._edge_char_center(page)
            self.assertEqual(cy, 506.0)
            page.set_cropbox(fitz.Rect(0, 0, 595, 506.0))
            self.assertEqual(page.cropbox.y1, 506.0)
            self.viewer.load_pdf(doc, 0, fit_view=False)
            self._app.processEvents()
            results = self.viewer._collect_search_matches("t")
            self.assertEqual(len(results), 1)
            # 残るのは内側のヒットだけ。
            self.assertLess(results[0]["raw_rect"][0], 100.0)
        finally:
            doc.close()


if __name__ == "__main__":
    unittest.main()
