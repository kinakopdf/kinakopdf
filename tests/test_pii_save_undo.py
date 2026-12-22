# -*- coding: utf-8 -*-
"""保存後に Undo すると個人情報が復旧する問題（監査 2026-12-22、U3 多機能版）
に対する再現・回帰テスト。

墨消しは保存後に復旧できないと表示しているのに、保存→Undo→再保存で
個人情報入りのファイルができてしまう問題の修正を確認する。
"""
import os
import tempfile
import unicodedata
import unittest

import fitz

from core.accounting_tools import (
    apply_pii_redactions,
    find_pii_candidates,
)
from core.commands import HistoryManager


def norm(text):
    return unicodedata.normalize("NFKC", text).replace("\xa0", " ")


def make_doc_with_lines(lines, pages=1):
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page(width=595, height=842)
        y = 80
        for line in lines:
            page.insert_text((72, y), line, fontsize=12, fontname="japan")
            y += 22
    return doc


class TestIrreversibleAfterSave(unittest.TestCase):
    def test_discard_keeps_later_commands(self):
        """復旧不可コマンドより後のコマンドは Undo 履歴に残ること。"""
        hm = HistoryManager()

        class FakeCommand:
            def __init__(self, irreversible=False):
                self.irreversible_after_save = irreversible

            def dispose(self):
                pass

        old = FakeCommand()
        redaction = FakeCommand(irreversible=True)
        later = FakeCommand()
        for cmd in (old, redaction, later):
            hm.push(cmd)
        self.assertEqual(len(hm.undo_stack), 3)
        hm.discard_irreversible_after_save()
        self.assertEqual(hm.undo_stack, [later])

    def test_discard_without_irreversible_is_noop(self):
        hm = HistoryManager()

        class FakeCommand:
            irreversible_after_save = False

            def dispose(self):
                pass

        cmds = [FakeCommand(), FakeCommand()]
        for cmd in cmds:
            hm.push(cmd)
        hm.discard_irreversible_after_save()
        self.assertEqual(hm.undo_stack, cmds)



class TestSaveThenUndoDoesNotRestorePii(unittest.TestCase):
    """保存→Undo→再保存で個人情報が復旧しないこと（GUI 経由の end-to-end）。

    墨消しダイアログと同じ経路（_trial_apply_to_pages、
    irreversible_after_save=True）で墨消しし、save_to_path で保存する。
    """

    def _make_window(self):
        from PyQt6.QtWidgets import QApplication
        from ui.main_window import MainWindow

        self._qt_app = QApplication.instance() or QApplication([])
        return MainWindow()

    def _redact_phone(self, win):
        doc = win.viewer.current_pdf
        cands = find_pii_candidates(doc)
        phone = [c for c in cands if c["kind"] == "phone"]
        self.assertEqual(len(phone), 1)
        win._trial_apply_to_pages(
            [0], lambda tmp: apply_pii_redactions(tmp, phone),
            irreversible_after_save=True)
        self.assertNotIn("03-1234-5678",
                         norm(win.viewer.current_pdf[0].get_text("text")))

    def test_save_undo_resave_keeps_redaction(self):
        import unittest.mock as mock

        win = self._make_window()
        try:
            doc = make_doc_with_lines(["電話 03-1234-5678 まで"])
            win.viewer.load_pdf(doc, 0, fit_view=False)
            self._redact_phone(win)
            with tempfile.TemporaryDirectory() as tmp:
                out1 = os.path.join(tmp, "saved1.pdf")
                out2 = os.path.join(tmp, "saved2.pdf")
                with mock.patch("ui.main_window.QMessageBox"):
                    win.save_to_path(out1)
                # 保存後に Undo しても個人情報は戻らないこと
                win.viewer.history.undo(win.viewer)
                self.assertNotIn(
                    "03-1234-5678",
                    norm(win.viewer.current_pdf[0].get_text("text")))
                # そのまま再保存しても、保存先に個人情報は入らないこと
                with mock.patch("ui.main_window.QMessageBox"):
                    win.save_to_path(out2)
                saved = fitz.open(out2)
                try:
                    self.assertNotIn("03-1234-5678",
                                     norm(saved[0].get_text("text")))
                finally:
                    saved.close()
        finally:
            win.viewer.history.mark_saved()
            win.close()

    def test_later_command_undo_still_works_after_save(self):
        """墨消し後の操作の Undo は保存後も使え、墨消しは復旧しないこと。"""
        import unittest.mock as mock
        from core.trial_tools import apply_stamp_to_doc

        win = self._make_window()
        try:
            doc = make_doc_with_lines(["電話 03-1234-5678 まで"])
            win.viewer.load_pdf(doc, 0, fit_view=False)
            self._redact_phone(win)
            win._trial_apply_to_pages(
                [0],
                lambda tmp: apply_stamp_to_doc(
                    tmp, 1, "stamp", fitz.Rect(20, 60, 80, 90), text="済"),
            )
            self.assertIn("済", win.viewer.current_pdf[0].get_text("text"))
            with tempfile.TemporaryDirectory() as tmp:
                out = os.path.join(tmp, "saved.pdf")
                with mock.patch("ui.main_window.QMessageBox"):
                    win.save_to_path(out)
            # スタンプの Undo はできる
            win.viewer.history.undo(win.viewer)
            text = norm(win.viewer.current_pdf[0].get_text("text"))
            self.assertNotIn("済", text)
            # だが個人情報は戻らない
            self.assertNotIn("03-1234-5678", text)
            # Redo でスタンプが戻り、個人情報は戻らない
            win.viewer.history.redo(win.viewer)
            text = norm(win.viewer.current_pdf[0].get_text("text"))
            self.assertIn("済", text)
            self.assertNotIn("03-1234-5678", text)
        finally:
            win.viewer.history.mark_saved()
            win.close()



if __name__ == "__main__":
    unittest.main()
