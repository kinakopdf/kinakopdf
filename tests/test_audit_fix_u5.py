# -*- coding: utf-8 -*-
"""監査 U5（main スクロール表示の検索ハイライト全件描画）の修正に対する
回帰テスト。

中核の修正（可視ページ分だけ描く）は tests/test_scroll_cover.py の
test_scroll_search_highlights_limited_to_visible_pages /
test_scroll_search_highlights_follow_scroll で確認済み。
ここではそれに加えて、次の3点を確かめる。

1. 画面外のヒットへ移動したとき、そのヒットが描かれること
   （描画を絞っても「次へ／前へ」の移動先は描かれる）。
2. ゼロ除算ガード（低）：幅・高さが 0 の変則的なページで
   _scroll_scene_point_to_raw が例外を出さず None を返すこと。
3. マーカーモードでの左ドラッグのパン（低）：Space+左ドラッグで
   画面が動き、マーカーのドラッグが始まらないこと。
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

    def test_scroll_scene_point_to_raw_zero_size_page(self):
        # 幅・高さが 0 の変則的なページでは、座標変換は例外を出さず
        # None を返すこと（ゼロ除算ガード）。
        self.viewer.set_scroll_mode(True)
        self._app.processEvents()
        orig_geometry = self.viewer._scroll_page_geometry
        self.viewer._scroll_page_geometry = lambda idx: (
            fitz.Rect(0, 0, 0, 0),
            fitz.Rect(0, 0, 0, 0),
            0,
        )
        try:
            from PyQt6.QtCore import QPointF

            self.assertIsNone(
                self.viewer._scroll_scene_point_to_raw(0, QPointF(10, 10))
            )
            self.assertIsNone(
                self.viewer._scroll_scene_rect_for_raw_rect(
                    0, fitz.Rect(0, 0, 10, 10)
                )
            )
            # マーカー追加・消去もそのページを飛ばして落ちないこと。
            self.assertEqual(
                self.viewer._add_highlights_in_scroll_rect(
                    self.viewer._scroll_page_rects[0]
                ),
                0,
            )
            self.assertFalse(
                self.viewer._erase_scroll_highlight_at(
                    self.viewer._scroll_page_rects[0].center()
                )
            )
        finally:
            self.viewer._scroll_page_geometry = orig_geometry

    def test_highlight_mode_space_left_drag_pans(self):
        # スクロール表示＋マーカーモードで Space+左ドラッグすると、
        # マーカーのドラッグではなく画面のパンになること。
        from PyQt6.QtCore import QEvent, QPointF, Qt
        from PyQt6.QtGui import QMouseEvent

        self.viewer.set_scroll_mode(True)
        self._app.processEvents()
        self.viewer.mode = "highlight"
        self.viewer._space_pressed = True
        # 前提：1ページでも画面に収まらず、縦スクロールに余地があること。
        self.assertGreater(self.viewer.verticalScrollBar().maximum(), 0)
        try:
            before = self.viewer.verticalScrollBar().value()
            press = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(400, 300),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            self.viewer.mousePressEvent(press)
            # マーカーのドラッグは始まっていないこと。
            self.assertIsNone(self.viewer._scroll_hl_start)
            self.assertIsNone(self.viewer.drag_rect_item)
            move = QMouseEvent(
                QEvent.Type.MouseMove,
                QPointF(400, 100),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            self.viewer.mouseMoveEvent(move)
            release = QMouseEvent(
                QEvent.Type.MouseButtonRelease,
                QPointF(400, 100),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            self.viewer.mouseReleaseEvent(release)
            self._app.processEvents()
            # 上へ 200px ドラッグしたので画面は下へ動き、スクロール値が増える。
            self.assertGreater(
                self.viewer.verticalScrollBar().value(), before
            )
            # マーカー注釈は追加されていないこと。
            self.assertEqual(self.viewer.page_annotations.get(0, []), [])
        finally:
            self.viewer._space_pressed = False

    def test_highlight_mode_left_drag_starts_marker_without_space(self):
        # 対照：Space なしの左ドラッグは従来どおりマーカーのドラッグになる。
        from PyQt6.QtCore import QEvent, QPointF, Qt
        from PyQt6.QtGui import QMouseEvent

        self.viewer.set_scroll_mode(True)
        self._app.processEvents()
        self.viewer.mode = "highlight"
        self.assertFalse(self.viewer._space_pressed)
        press = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(400, 300),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        self.viewer.mousePressEvent(press)
        self.assertIsNotNone(self.viewer._scroll_hl_start)
        self.assertIsNotNone(self.viewer.drag_rect_item)
        release = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            QPointF(400, 300),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        self.viewer.mouseReleaseEvent(release)
        self.assertIsNone(self.viewer._scroll_hl_start)


if __name__ == "__main__":
    unittest.main()
