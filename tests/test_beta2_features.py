# -*- coding: utf-8 -*-
"""ベータ2（フォルダDnD／サブPDF履歴／ストア版アイコン対策）のテスト。

- フォルダを画面へドラッグ＆ドロップすると、フォルダ一括読み込みが始まる
- サブPDFの「履歴」メニューが通常の最近のファイル一覧と連動する
- パッケージ実行の検出（この環境では False）
"""
import os
import tempfile
import time
import unittest
from pathlib import Path

from PyQt6.QtCore import QMimeData, QPoint, QPointF, QSettings, Qt, QUrl
from PyQt6.QtGui import QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import QApplication


def _process_events_for(seconds=0.6):
    app = QApplication.instance()
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


class TestBeta2Features(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        settings = QSettings("SecureLocalPDFEditor", "SecureLocalPDFEditor")
        settings.setValue("recent_files", [])
        settings.sync()

    def tearDown(self):
        settings = QSettings("SecureLocalPDFEditor", "SecureLocalPDFEditor")
        settings.setValue("recent_files", [])
        settings.sync()

    def test_is_packaged_app_false_on_this_platform(self):
        from core.geometry import is_packaged_app

        # テスト環境（Linux）ではパッケージ実行ではない
        self.assertFalse(is_packaged_app())

    def test_folder_drop_starts_folder_load(self):
        from ui.main_window import MainWindow

        win = MainWindow()
        try:
            called = []
            win._load_folder_as_book = lambda d: called.append(d)
            # 接続し直し（差し替えたメソッドへ向ける）
            try:
                win.viewer.folderDroppedOnViewer.disconnect()
            except Exception:
                pass
            win.viewer.folderDroppedOnViewer.connect(
                lambda d: called.append(d)
            )
            with tempfile.TemporaryDirectory() as td:
                mime = QMimeData()
                mime.setUrls([QUrl.fromLocalFile(td)])
                enter = QDragEnterEvent(
                    QPoint(10, 10),
                    Qt.DropAction.CopyAction,
                    mime,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                )
                win.viewer.dragEnterEvent(enter)
                self.assertTrue(enter.isAccepted())
                drop = QDropEvent(
                    QPointF(10, 10),
                    Qt.DropAction.CopyAction,
                    mime,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                )
                win.viewer.dropEvent(drop)
                _process_events_for()
                # QUrl.toLocalFile() は Windows では区切り文字を "/" に
                # 正規化するため、tempfile の "\" 付きパスと文字列では
                # 一致しない。Path 同士で比べる（区切り文字を吸収する）。
                self.assertEqual([Path(p) for p in called], [Path(td)])
        finally:
            win.close()

    def test_sub_history_menu_uses_recent_files(self):
        from ui.main_window import MainWindow

        win = MainWindow()
        try:
            with tempfile.TemporaryDirectory() as td:
                paths = []
                for name in ("alpha.pdf", "beta.pdf"):
                    p = os.path.join(td, name)
                    with open(p, "wb") as f:
                        f.write(b"%PDF-1.4\n")
                    paths.append(p)
                for p in paths:
                    win._add_recent_file(p)
                pm = win.page_manager
                pm._refresh_sub_history_menu()
                texts = [a.text() for a in pm.menu_sub_history.actions()]
                self.assertIn("alpha.pdf", texts)
                self.assertIn("beta.pdf", texts)
                # 選ぶと load_sub_pdf_from_path にそのパスが渡る
                loaded = []
                pm.load_sub_pdf_from_path = lambda fp: loaded.append(fp)
                pm._refresh_sub_history_menu()
                for act in pm.menu_sub_history.actions():
                    if act.text() == "alpha.pdf":
                        act.trigger()
                self.assertEqual(loaded, [os.path.abspath(paths[0])])
        finally:
            win.close()

    def test_sub_history_menu_empty_state(self):
        from ui.main_window import MainWindow

        win = MainWindow()
        try:
            pm = win.page_manager
            pm._refresh_sub_history_menu()
            actions = pm.menu_sub_history.actions()
            self.assertEqual(len(actions), 1)
            self.assertFalse(actions[0].isEnabled())
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
