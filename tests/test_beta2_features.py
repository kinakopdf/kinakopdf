# -*- coding: utf-8 -*-
"""ベータ2（サブPDF履歴）のテスト。

- サブPDFの「履歴」メニューが通常の最近のファイル一覧と連動する
"""
import os
import tempfile
import unittest

from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QApplication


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
