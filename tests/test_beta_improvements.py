# -*- coding: utf-8 -*-
"""ベータ版の機能改善（2026-11-24、MIWA 依頼）に対するテスト。

- ページ並び替えへの「逆順にする」追加：全ページが逆順になり、
  Undo で戻ること。
- サブPDFのファイル名の右に「新規ウインドウで開く」追加：
  サブPDFを読み込むとボタンが有効になり、押すとサブPDFの
  パスで新規ウインドウが開くこと。
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fitz


def _make_pdf_bytes(texts):
    doc = fitz.open()
    for t in texts:
        page = doc.new_page(width=300, height=300)
        page.insert_text((20, 40), t, fontsize=12)
    try:
        return doc.tobytes()
    finally:
        doc.close()


class _WindowTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        from ui.main_window import MainWindow

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.window = MainWindow()
        self.window.show()
        self._app.processEvents()
        self.addCleanup(self._cleanup_window)

    def _cleanup_window(self):
        win = self.window
        if win is None:
            return
        try:
            win.page_manager._thumb_timer.stop()
        except Exception:
            pass
        try:
            win.viewer.current_pdf = None
        except Exception:
            pass
        try:
            win.viewer.history.mark_saved()
        except Exception:
            pass
        try:
            win.close()
        except Exception:
            pass
        self.window = None

    def _write_pdf(self, name, texts):
        path = Path(self._tmp.name) / name
        path.write_bytes(_make_pdf_bytes(texts))
        return str(path)

    def _open(self, path):
        self.window.open_file_from_path(path)
        self._app.processEvents()


class TestReverseAllPages(_WindowTestBase):
    def test_reverse_and_undo(self):
        path = self._write_pdf("main.pdf", ["P1", "P2", "P3"])
        self._open(path)
        pm = self.window.page_manager
        doc = self.window.viewer.current_pdf
        self.assertEqual(
            [doc[i].get_text().strip() for i in range(3)],
            ["P1", "P2", "P3"])

        pm.reverse_all_pages()
        self._app.processEvents()
        doc = self.window.viewer.current_pdf
        self.assertEqual(
            [doc[i].get_text().strip() for i in range(3)],
            ["P3", "P2", "P1"])

        self.window.viewer.history.undo(self.window.viewer)
        self._app.processEvents()
        doc = self.window.viewer.current_pdf
        self.assertEqual(
            [doc[i].get_text().strip() for i in range(3)],
            ["P1", "P2", "P3"])


class TestSubNewWindowButton(_WindowTestBase):
    def test_button_enables_and_opens_sub_in_new_window(self):
        main_path = self._write_pdf("main.pdf", ["M1"])
        sub_path = self._write_pdf("source.pdf", ["S1", "S2"])
        self._open(main_path)
        pm = self.window.page_manager

        self.assertFalse(pm.btn_open_sub_new_window.isEnabled())

        pm.load_sub_pdf_from_path(sub_path)
        self._app.processEvents()
        self.assertTrue(pm.btn_open_sub_new_window.isEnabled())
        self.assertIn("source.pdf", pm.lbl_sub.text())

        with mock.patch.object(
                self.window, "spawn_new_window") as spawn:
            pm.btn_open_sub_new_window.click()
            spawn.assert_called_once_with(sub_path)


class TestPageManagerFullscreenButtons(_WindowTestBase):
    """ページ管理の全画面まわり: ボタンの役割が重ならないこと。

    全画面のあいだは「全画面をやめる」と役割が重なる「ドックに戻す」を
    隠す（MIWA 2026-11-30 の実機フィードバックへの対応）。
    """

    def test_redock_button_visibility_follows_state(self):
        path = self._write_pdf("main.pdf", ["P1"])
        self._open(path)
        pm = self.window.page_manager

        self.assertEqual(pm.btn_redock.text(), "↩ ドックに戻す")
        # ドック内では出ない
        self.assertFalse(pm.btn_redock.isVisibleTo(pm))

        # 切り離すと出る
        pm.setFloating(True)
        self._app.processEvents()
        self.assertTrue(pm.btn_redock.isVisibleTo(pm))

        # 全画面にすると隠れる（「全画面をやめる」と役割が重なるため）
        pm.toggle_fullscreen()
        self._app.processEvents()
        self.assertTrue(pm.isFullScreen())
        self.assertFalse(pm.btn_redock.isVisibleTo(pm))
        self.assertEqual(pm.btn_fullscreen.text(), "全画面をやめる")

        # 全画面をやめると、また出る
        pm.toggle_fullscreen()
        self._app.processEvents()
        self.assertFalse(pm.isFullScreen())
        self.assertTrue(pm.btn_redock.isVisibleTo(pm))
        self.assertEqual(pm.btn_fullscreen.text(), "全画面")

        # ドックに戻すと隠れる
        pm.return_to_dock()
        self._app.processEvents()
        self.assertFalse(pm.isFloating())
        self.assertFalse(pm.btn_redock.isVisibleTo(pm))


class TestSpreadReaderExitFullscreen(unittest.TestCase):
    """見開きリーダー: 全画面を抜けたら「残ったまま」にならないこと。

    MIWA 2026-11-30 の実機報告への対策: 解除後はタイトルバー付きの
    通常ウインドウで、最大化でも画面いっぱいでもない大きさに戻る。
    """

    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])

    def _make_reader(self):
        import fitz

        from ui.spread_reader import FullscreenSpreadReader

        doc = fitz.open()
        for _ in range(4):
            doc.new_page(width=595, height=842)
        self.addCleanup(doc.close)
        reader = FullscreenSpreadReader(doc=doc, start_page=0, viewer=None)
        self.addCleanup(reader.close)
        self._app.processEvents()
        return reader

    def test_exit_fullscreen_returns_to_normal_window(self):
        from PyQt6.QtCore import Qt

        reader = self._make_reader()
        self.assertTrue(reader.isFullScreen())

        reader.set_fullscreen(False)
        self._app.processEvents()

        self.assertFalse(reader.isFullScreen())
        self.assertFalse(reader.isMaximized())
        self.assertTrue(
            reader.windowFlags() & Qt.WindowType.WindowTitleHint)
        avail = reader.screen().availableGeometry()
        # 画面が十分大きい環境では、標準サイズ (1100x800) へ戻って
        # 画面いっぱいにはならないこと。小さい画面 (offscreen の
        # 800x600 等) では標準サイズ自体が画面いっぱいになるので除外
        if avail.width() > 1100 + 16 and avail.height() > 800 + 16:
            fills = (reader.width() >= avail.width() - 16
                     and reader.height() >= avail.height() - 16)
            self.assertFalse(fills)
        self.assertLessEqual(
            reader.width(), 1100 if avail.width() > 1100 else avail.width())

    def test_exit_after_maximize_cycle_is_not_maximized(self):
        reader = self._make_reader()
        reader.set_fullscreen(False)
        self._app.processEvents()
        reader.showMaximized()
        self._app.processEvents()
        reader.set_fullscreen(True)
        self._app.processEvents()
        reader.set_fullscreen(False)
        self._app.processEvents()

        self.assertFalse(reader.isFullScreen())
        self.assertFalse(reader.isMaximized())


if __name__ == "__main__":
    unittest.main()
