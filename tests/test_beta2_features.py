# -*- coding: utf-8 -*-
"""ベータ2（フォルダDnD）のテスト。

- フォルダを画面へドラッグ＆ドロップすると、フォルダ一括読み込みが始まる

なお main 版にあるサブPDF「履歴」メニューとパッケージ実行の検出の
テストは、監査の直しではないベータ2の機能（履歴ボタン・ストア版対策）
に依存するため、この版には入れていない。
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

if __name__ == "__main__":
    unittest.main()
