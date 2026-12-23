# -*- coding: utf-8 -*-
"""ページスクロール表示（ベータ版）と全画面の表紙ボタンに対するテスト。

- スクロール表示：全ページが縦に並ぶこと、ページ位置の判定、
  スクロールでの現在ページの追従、1ページ表示への復帰。
- 表紙：見開きの組み立てで表紙あり/なしが変わること、
  全画面リーダーの「📕 表紙」ボタンで切り替えられること。
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fitz


def _make_doc(page_sizes):
    doc = fitz.open()
    for i, (w, h) in enumerate(page_sizes):
        page = doc.new_page(width=w, height=h)
        page.insert_text((40, 60), f"page {i + 1}", fontsize=16)
    return doc


def _make_many_hits_doc(pages=20, per_page=200):
    """1ページに per_page 件の「test」を含む文書を作る（監査 B-3 の再現用）。"""
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_textbox(
            fitz.Rect(40, 40, 555, 800), ("test " * per_page).strip(), fontsize=10
        )
    return doc


class TestScrollDisplay(unittest.TestCase):
    """通常画面のページスクロール表示。"""

    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])
        from ui.pdf_viewer import PDFViewer

        cls._viewer_cls = PDFViewer

    def setUp(self):
        self.doc = _make_doc([(595, 842), (595, 842), (420, 595), (595, 842)])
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

    def test_scroll_layout_stacks_pages_vertically(self):
        self.viewer.set_scroll_mode(True)
        self.assertTrue(self.viewer.scroll_mode)
        rects = self.viewer._scroll_page_rects
        self.assertEqual(sorted(rects), [0, 1, 2, 3])
        # 縦に並んでいる（上端が単調に増える）こと
        tops = [rects[i].top() for i in range(4)]
        self.assertEqual(tops, sorted(tops))
        self.assertTrue(all(tops[i + 1] > rects[i].bottom() for i in range(3)))
        # 幅は画面幅に収まっていること
        for i in range(4):
            self.assertLessEqual(rects[i].width(), self.viewer.viewport().width())
        # 見えているページは描画済みであること
        self.assertTrue(len(self.viewer._scroll_rendered) >= 1)

    def test_scroll_page_at_scene_pos(self):
        self.viewer.set_scroll_mode(True)
        rects = self.viewer._scroll_page_rects
        for i in range(4):
            center = rects[i].center()
            self.assertEqual(self.viewer._scroll_page_at_scene_pos(center), i)

    def test_scroll_to_page_updates_current_page(self):
        self.viewer.set_scroll_mode(True)
        self.assertTrue(self.viewer._scroll_to_page(2))
        self.assertEqual(self.viewer.current_page_idx, 2)
        self.assertTrue(self.viewer._scroll_to_page(0))
        self.assertEqual(self.viewer.current_page_idx, 0)

    def test_load_pdf_in_scroll_mode_scrolls_instead_of_switching(self):
        self.viewer.set_scroll_mode(True)
        self.viewer.load_pdf(self.doc, 3, fit_view=True)
        self.assertTrue(self.viewer.scroll_mode)
        self.assertEqual(self.viewer.current_page_idx, 3)
        self.assertEqual(len(self.viewer._scroll_page_rects), 4)

    def test_go_next_prev_page_in_scroll_mode(self):
        self.viewer.set_scroll_mode(True)
        self.assertTrue(self.viewer.go_next_page())
        self.assertEqual(self.viewer.current_page_idx, 1)
        self.assertTrue(self.viewer.go_prev_page())
        self.assertEqual(self.viewer.current_page_idx, 0)

    def test_exit_scroll_mode_restores_single_page(self):
        self.viewer.set_scroll_mode(True)
        self.viewer._scroll_to_page(2)
        self.viewer.set_scroll_mode(False)
        self.assertFalse(self.viewer.scroll_mode)
        self.assertEqual(self.viewer.current_page_idx, 2)
        self.assertIsNotNone(self.viewer._base_pixmap_item)

    def test_scroll_zoom_changes_layout(self):
        self.viewer.set_scroll_mode(True)
        before = self.viewer._scroll_page_rects[0].width()
        self.viewer.zoom_in()
        after = self.viewer._scroll_page_rects[0].width()
        self.assertGreater(after, before)
        self.viewer.zoom_out()
        self.viewer.zoom_out()
        self.assertLess(self.viewer._scroll_page_rects[0].width(), after)

    def test_scroll_mode_without_doc_is_rejected(self):
        viewer = self._viewer_cls()
        viewer.resize(800, 600)
        viewer.show()
        viewer.set_scroll_mode(True)
        self.assertFalse(viewer.scroll_mode)
        viewer.close()
        self._app.processEvents()

    def test_scroll_pixmap_cache_invalidated_on_render_page(self):
        # 内容の変更（コマンドの実行・Undo/Redo）で render_page が呼ばれたら、
        # 古い画像キャッシュではなく現在の内容で描き直されること。
        self.viewer.set_scroll_mode(True)
        self.viewer._render_scroll_page(0)
        key = next(k for k in self.viewer._scroll_pixmap_cache if k[0] == 0)
        before = self.viewer._scroll_pixmap_cache[key].toImage()
        self.doc[0].insert_text((40, 400), "CHANGED TEXT", fontsize=40)
        self.viewer.render_page()
        self._app.processEvents()
        self.assertIn(key, self.viewer._scroll_pixmap_cache)
        after = self.viewer._scroll_pixmap_cache[key].toImage()
        self.assertEqual(before.size(), after.size())
        self.assertNotEqual(before, after)

    def test_scroll_layout_rebuilt_when_page_deleted_via_load_pdf(self):
        # ページ削除を load_pdf で通知してくるコマンド系でも、
        # スクロール表示の並びが新しいページ数で作り直されること。
        self.viewer.set_scroll_mode(True)
        self.assertEqual(len(self.viewer._scroll_page_rects), 4)
        del self.doc[3]
        self.viewer.load_pdf(self.doc, 0, fit_view=True)
        self.assertTrue(self.viewer.scroll_mode)
        self.assertEqual(len(self.viewer._scroll_page_rects), 3)

    def test_scroll_layout_rebuilt_when_page_rotated_via_load_pdf(self):
        self.viewer.set_scroll_mode(True)
        rect_before = self.viewer._scroll_page_rects[0]
        self.assertGreater(rect_before.height(), rect_before.width())
        self.doc[0].set_rotation(90)
        self.viewer.load_pdf(self.doc, 0, fit_view=True)
        rect_after = self.viewer._scroll_page_rects[0]
        self.assertGreater(rect_after.width(), rect_after.height())

    def test_scroll_pixmap_includes_annotations(self):
        # スクロール表示のページ画像に、自分で付けた注釈（マーカー）が
        # 描き込まれて見えること。
        self.viewer.set_scroll_mode(True)
        target_w = int(self.viewer._scroll_page_rects[0].width())
        plain = self.viewer._render_scroll_page_pixmap(0, target_w).toImage()
        self.viewer.page_annotations[0] = [
            {
                "type": "highlight",
                "rect": (100.0, 100.0, 400.0, 200.0),
                "color": (1.0, 0.85, 0.0),
                "opacity": 0.45,
            }
        ]
        marked = self.viewer._render_scroll_page_pixmap(0, target_w).toImage()
        self.assertEqual(plain.size(), marked.size())
        self.assertNotEqual(plain, marked)

    def test_scroll_search_highlights_use_scroll_coordinates(self):
        # 検索ハイライトが、ヒットしたページのスクロール矩形の中に
        # 描かれること（1ページ表示用の座標で描かれないこと）。
        # 可視ページ分だけ描くため、描かれた分だけ確認する。
        self.viewer.set_scroll_mode(True)
        count = self.viewer.perform_text_search("page")
        self.assertEqual(count, 4)
        self._app.processEvents()
        group = self.viewer.search_highlight_group
        self.assertIsNotNone(group)
        children = group.childItems()
        visible_pages = self.viewer._scroll_search_visible_pages()
        expected = sum(
            1 for e in self.viewer.search_results if e["page_idx"] in visible_pages
        )
        self.assertEqual(len(children), expected)
        self.assertGreater(len(children), 0)
        drawn_pages = set()
        for item in children:
            center = item.sceneBoundingRect().center()
            page_idx = self.viewer._scroll_page_at_scene_pos(center)
            self.assertIsNotNone(page_idx)
            drawn_pages.add(page_idx)
            page_rect = self.viewer._scroll_page_rects[page_idx]
            self.assertTrue(
                page_rect.adjusted(-12, -12, 12, 12).contains(center),
                f"page {page_idx} のハイライト中心 {center} が "
                f"ページ矩形 {page_rect} の外にある",
            )
        self.assertEqual(drawn_pages, visible_pages)

    def test_scroll_search_highlights_limited_to_visible_pages(self):
        # 監査 B-3 の再現：20ページ×200件のヒットがあっても、
        # スクロール表示では可視ページ（＋上下1画面分の余白）と
        # 現在の検索対象のページ分だけハイライトを描くこと。
        doc = _make_many_hits_doc(pages=20, per_page=200)
        try:
            self.viewer.load_pdf(doc, 0, fit_view=False)
            self._app.processEvents()
            self.viewer.set_scroll_mode(True)
            self._app.processEvents()
            count = self.viewer.perform_text_search("test")
            self.assertEqual(count, 4000)
            self._app.processEvents()
            group = self.viewer.search_highlight_group
            self.assertIsNotNone(group)
            children = group.childItems()
            visible_pages = self.viewer._scroll_search_visible_pages()
            expected = sum(
                1 for e in self.viewer.search_results if e["page_idx"] in visible_pages
            )
            self.assertEqual(len(children), expected)
            # 全件（4000件）ではなく可視範囲分だけ
            self.assertLess(len(children), 1000)
            self.assertGreater(len(children), 0)
            # 描き直し1回が速いこと（修正前は4000件で約0.5〜2秒）。
            # しきい値は統合時の実測で 0.3 秒に戻した（形状キャッシュありの
            # 描き直しは同環境で約 0.013〜0.022 秒、キャッシュなしでも
            # 約 0.056〜0.097 秒で、0.3 秒に十分余裕がある）。
            # 描画件数の絞り込み自体は上の assertLess(< 1000) で確かめる。
            import time

            self.viewer._search_hl_cache_key = None
            t0 = time.perf_counter()
            self.viewer._update_search_highlight_items()
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.3)
        finally:
            doc.close()

    def test_scroll_search_highlights_follow_scroll(self):
        # スクロールするとハイライトも追従し、画面外のページ分は消え、
        # 新しく見えたページ分が描かれること。
        doc = _make_many_hits_doc(pages=20, per_page=200)
        try:
            self.viewer.load_pdf(doc, 0, fit_view=False)
            self._app.processEvents()
            self.viewer.set_scroll_mode(True)
            self._app.processEvents()
            self.viewer.perform_text_search("test")
            self._app.processEvents()
            first_pages = {
                e["page_idx"]
                for e in self.viewer.search_results
                if e["page_idx"] in self.viewer._scroll_search_visible_pages()
            }
            self.assertIn(0, first_pages)
            self.viewer._scroll_to_page(19)
            self._app.processEvents()
            group = self.viewer.search_highlight_group
            self.assertIsNotNone(group)
            children = group.childItems()
            visible_pages = self.viewer._scroll_search_visible_pages()
            self.assertIn(19, visible_pages)
            expected = sum(
                1 for e in self.viewer.search_results if e["page_idx"] in visible_pages
            )
            self.assertEqual(len(children), expected)
            self.assertLess(len(children), 1000)
            self.assertGreater(len(children), 0)
            # 描かれたハイライトのページを確認する。19ページ分は新しく
            # 描かれ、途中のページ（例：5ページ）分は描かれない。
            # 0ページは現在の検索対象（先頭のヒット）があるため残る。
            drawn_pages = set()
            for item in children:
                center = item.sceneBoundingRect().center()
                drawn_pages.add(self.viewer._scroll_page_at_scene_pos(center))
            self.assertIn(19, drawn_pages)
            self.assertNotIn(5, drawn_pages)
            self.assertEqual(drawn_pages, visible_pages)
        finally:
            doc.close()

    def test_scroll_search_collect_many_hits_is_fast(self):
        # 監査 B-3 再監査の再現：20ページ×1000件（20000件）の検索で、
        # ヒット収集が二乗コストだったため約66秒かかっていた。
        # 重複除去の空間グリッド化で数秒以内になること。
        # （時間の上限はゆるめに取り、CIでのばらつきに備える）
        import time

        doc = _make_many_hits_doc(pages=20, per_page=1000)
        try:
            self.viewer.load_pdf(doc, 0, fit_view=False)
            self._app.processEvents()
            t0 = time.perf_counter()
            results = self.viewer._collect_search_matches("test")
            elapsed = time.perf_counter() - t0
            self.assertEqual(len(results), 20000)
            self.assertLess(elapsed, 10.0)
        finally:
            doc.close()

    def test_search_hit_dedupe_index_matches_brute_force(self):
        # 重複除去の空間グリッドが、全走査の any(intersects) と同じ
        # 判定を返すこと。重複の意味（面積をもって重なる矩形を
        # 同じヒットとみなす）を変えていないことの確認。
        import random

        from ui.pdf_viewer import _SearchHitDedupeIndex

        rng = random.Random(20261222)
        rects = []
        for _ in range(300):
            x0 = rng.uniform(0, 550)
            y0 = rng.uniform(0, 800)
            rects.append(
                fitz.Rect(x0, y0, x0 + rng.uniform(2, 60), y0 + rng.uniform(2, 30))
            )
        # セル境界（32の倍数）に接する矩形も混ぜる
        rects.append(fitz.Rect(64.0, 64.0, 96.0, 80.0))
        rects.append(fitz.Rect(96.0, 64.0, 128.0, 80.0))
        rects.append(fitz.Rect(0.0, 0.0, 32.0, 32.0))
        rects.append(fitz.Rect(32.0, 0.0, 64.0, 32.0))
        index = _SearchHitDedupeIndex()
        for r in rects:
            index.add(r)
        queries = []
        for _ in range(300):
            x0 = rng.uniform(0, 550)
            y0 = rng.uniform(0, 800)
            queries.append(
                fitz.Rect(x0, y0, x0 + rng.uniform(2, 60), y0 + rng.uniform(2, 30))
            )
        queries.append(fitz.Rect(96.0, 64.0, 100.0, 70.0))
        queries.append(fitz.Rect(64.0, 96.0, 96.0, 128.0))
        for q in queries:
            expected = any(r.intersects(q) for r in rects)
            self.assertEqual(index.intersects_any(q), expected, f"intersects_any {q}")
            self.assertEqual(
                index.intersects_any_coords(q.x0, q.y0, q.x1, q.y1),
                expected,
                f"intersects_any_coords {q}",
            )

    def test_scroll_search_highlight_cache_invalidated_on_structure_change(self):
        # ハイライト描画のキャッシュ鍵にページ構成の署名が入っていること。
        # 署名が変われば、見えているページが同じでも描き直す。
        self.viewer.set_scroll_mode(True)
        self.viewer.perform_text_search("page")
        self._app.processEvents()
        first_group = self.viewer.search_highlight_group
        self.assertIsNotNone(first_group)
        self.viewer._scroll_signature = ("changed",)
        self.viewer._update_search_highlight_items()
        self.assertIsNotNone(self.viewer.search_highlight_group)
        self.assertIsNot(self.viewer.search_highlight_group, first_group)

    def test_scroll_go_to_search_result_keeps_scroll_mode(self):
        self.viewer.set_scroll_mode(True)
        self.viewer.perform_text_search("page")
        self.viewer.go_to_search_result(3)
        self._app.processEvents()
        self.assertTrue(self.viewer.scroll_mode)
        self.assertEqual(self.viewer.current_page_idx, 3)

    def test_add_highlights_in_scroll_rect_single_page(self):
        from PyQt6.QtCore import QRectF

        self.viewer.set_scroll_mode(True)
        rect = self.viewer._scroll_page_rects[1]
        drag = QRectF(
            rect.x() + rect.width() * 0.2,
            rect.y() + rect.height() * 0.2,
            rect.width() * 0.5,
            rect.height() * 0.2,
        )
        added = self.viewer._add_highlights_in_scroll_rect(drag)
        self.assertEqual(added, 1)
        anns = self.viewer.page_annotations.get(1, [])
        self.assertEqual(len(anns), 1)
        self.assertEqual(anns[0]["type"], "highlight")
        raw = fitz.Rect(anns[0]["rect"])
        page_rect = self.doc[1].rect
        self.assertTrue(page_rect.contains(raw))
        # Undoで取り消せること
        self.viewer.history.undo(self.viewer)
        self.assertEqual(len(self.viewer.page_annotations.get(1, [])), 0)

    def test_add_highlights_in_scroll_rect_spanning_pages(self):
        from PyQt6.QtCore import QRectF

        self.viewer.set_scroll_mode(True)
        r0 = self.viewer._scroll_page_rects[0]
        r1 = self.viewer._scroll_page_rects[1]
        drag = QRectF(
            r0.x() + 50,
            r0.bottom() - 40,
            200,
            (r1.y() + 40) - (r0.bottom() - 40),
        )
        added = self.viewer._add_highlights_in_scroll_rect(drag)
        self.assertEqual(added, 2)
        self.assertEqual(len(self.viewer.page_annotations.get(0, [])), 1)
        self.assertEqual(len(self.viewer.page_annotations.get(1, [])), 1)
        # 1回の Undo で両ページ分が取り消せること
        self.viewer.history.undo(self.viewer)
        self.assertEqual(len(self.viewer.page_annotations.get(0, [])), 0)
        self.assertEqual(len(self.viewer.page_annotations.get(1, [])), 0)

    def test_erase_scroll_highlight_at(self):
        from PyQt6.QtCore import QRectF

        self.viewer.set_scroll_mode(True)
        rect = self.viewer._scroll_page_rects[0]
        drag = QRectF(
            rect.x() + rect.width() * 0.2,
            rect.y() + rect.height() * 0.2,
            rect.width() * 0.5,
            rect.height() * 0.2,
        )
        self.viewer._add_highlights_in_scroll_rect(drag)
        self.assertEqual(len(self.viewer.page_annotations.get(0, [])), 1)
        self.assertTrue(self.viewer._erase_scroll_highlight_at(drag.center()))
        self.assertEqual(len(self.viewer.page_annotations.get(0, [])), 0)
        # 何もない場所では消去しない
        from PyQt6.QtCore import QPointF

        far = rect.bottomRight() - QPointF(5, 5)
        self.assertFalse(self.viewer._erase_scroll_highlight_at(far))


class TestScrollModeTransitions(unittest.TestCase):
    """スクロール表示と編集モードの切り替え（MainWindow側）。"""

    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])
        from ui.main_window import MainWindow

        cls._window_cls = MainWindow

    def setUp(self):
        import tempfile

        self.doc = _make_doc([(595, 842), (595, 842)])
        fd, self.path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        self.doc.save(self.path)
        self.window = self._window_cls()
        self.window.show()
        self.window.viewer.load_pdf(fitz.open(self.path), 0)
        self._app.processEvents()

    def tearDown(self):
        self.window.close()
        if not self.doc.is_closed:
            self.doc.close()
        if os.path.exists(self.path):
            os.unlink(self.path)
        self._app.processEvents()

    def test_highlight_mode_keeps_scroll_mode(self):
        v = self.window.viewer
        v.set_scroll_mode(True)
        self.window.set_mode("highlight")
        self.assertTrue(v.scroll_mode)
        self.assertEqual(v.mode, "highlight")

    def test_other_edit_mode_exits_scroll_mode(self):
        v = self.window.viewer
        v.set_scroll_mode(True)
        self.window.set_mode("draw")
        self.assertFalse(v.scroll_mode)
        self.assertEqual(v.mode, "draw")

    def test_entering_scroll_resets_edit_mode_to_view(self):
        v = self.window.viewer
        self.window.set_mode("draw")
        self.assertEqual(v.mode, "draw")
        self.window.act_scroll_mode.setChecked(True)
        self.window.toggle_scroll_mode()
        self.assertTrue(v.scroll_mode)
        self.assertEqual(v.mode, "view")

    def test_entering_scroll_keeps_highlight_mode(self):
        v = self.window.viewer
        self.window.set_mode("highlight")
        self.window.act_scroll_mode.setChecked(True)
        self.window.toggle_scroll_mode()
        self.assertTrue(v.scroll_mode)
        self.assertEqual(v.mode, "highlight")


class TestCoverToggle(unittest.TestCase):
    """全画面見開きの表紙の有無。"""

    def test_build_spreads_cover_on_and_off(self):
        from ui.spread_engine import SpreadLayoutEngine

        doc = _make_doc([(595, 842)] * 5)
        try:
            with_cover = SpreadLayoutEngine.build_spreads(doc, cover_single=True)
            self.assertEqual([s.page_indices for s in with_cover], [[0], [1, 2], [3, 4]])
            without_cover = SpreadLayoutEngine.build_spreads(doc, cover_single=False)
            self.assertEqual([s.page_indices for s in without_cover], [[0, 1], [2, 3], [4]])
        finally:
            doc.close()

    def test_reader_cover_button_toggles(self):
        from PyQt6.QtWidgets import QApplication
        from ui.spread_reader import FullscreenSpreadReader

        app = QApplication.instance() or QApplication([])
        doc = _make_doc([(595, 842)] * 5)
        try:
            reader = FullscreenSpreadReader(doc=doc, start_page=0, cover_single=True)
            reader.show()
            app.processEvents()
            try:
                self.assertTrue(hasattr(reader, "btn_hud_cover"))
                self.assertTrue(reader.btn_hud_cover.isChecked())
                self.assertEqual(
                    [s.page_indices for s in reader.spreads], [[0], [1, 2], [3, 4]]
                )
                reader.btn_hud_cover.click()
                self.assertFalse(reader.cover_single)
                self.assertFalse(reader.btn_hud_cover.isChecked())
                self.assertEqual(
                    [s.page_indices for s in reader.spreads], [[0, 1], [2, 3], [4]]
                )
                reader.btn_hud_cover.click()
                self.assertTrue(reader.cover_single)
                self.assertTrue(reader.btn_hud_cover.isChecked())
            finally:
                reader.close()
        finally:
            doc.close()
        app.processEvents()


if __name__ == "__main__":
    unittest.main()
