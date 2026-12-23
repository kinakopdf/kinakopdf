# -*- coding: utf-8 -*-
"""ベータ2 フォルダ一括読み込みの監査指摘（U4）の再現テスト。

- 件数・サイズ・総ページ数の上限
- 権限なしフォルダの未処理例外（root 実行では chmod 000 でも読めて
  しまうため、iterdir をモックして PermissionError を再現する）
- フォルダ外を指すシンボリックリンクの混入
- 隠しファイル（ドット始まり）の除外
- 複数フォルダの同時ドロップ
- 進捗コールバックとキャンセル
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fitz
from PyQt6.QtCore import QMimeData, QPointF, Qt, QUrl
from PyQt6.QtGui import QDropEvent
from PyQt6.QtWidgets import QApplication


def _write_pdf(path, pages=1):
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page(width=200, height=200)
        page.insert_text((20, 40), f"page {i}", fontsize=12)
    doc.save(path)
    doc.close()


def _process_events_for(seconds=0.6):
    app = QApplication.instance()
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


class TestFolderScanHardening(unittest.TestCase):
    def test_dot_hidden_files_excluded(self):
        from core.pdf_loader import find_pdf_files_in_folder

        with tempfile.TemporaryDirectory() as tmp:
            _write_pdf(os.path.join(tmp, "visible.pdf"))
            _write_pdf(os.path.join(tmp, ".hidden.pdf"))
            _write_pdf(os.path.join(tmp, "._resource.pdf"))
            _write_pdf(os.path.join(tmp, ".DS_Store.pdf"))
            paths, excluded = find_pdf_files_in_folder(tmp)
            names = [Path(p).name for p in paths]
            self.assertEqual(names, ["visible.pdf"])

    def test_symlink_outside_folder_excluded_and_reported(self):
        from core.pdf_loader import find_pdf_files_in_folder

        with tempfile.TemporaryDirectory() as tmp:
            outside = os.path.join(tmp, "outside")
            os.mkdir(outside)
            _write_pdf(os.path.join(outside, "secret.pdf"))
            folder = os.path.join(tmp, "docs")
            os.mkdir(folder)
            _write_pdf(os.path.join(folder, "real.pdf"))
            os.symlink(
                os.path.join(outside, "secret.pdf"),
                os.path.join(folder, "link_out.pdf"),
            )
            paths, excluded = find_pdf_files_in_folder(folder)
            names = [Path(p).name for p in paths]
            self.assertEqual(names, ["real.pdf"])
            self.assertEqual(len(excluded), 1)
            self.assertEqual(excluded[0][0], "link_out.pdf")

    def test_symlink_inside_folder_is_included_once(self):
        from core.pdf_loader import find_pdf_files_in_folder

        with tempfile.TemporaryDirectory() as tmp:
            _write_pdf(os.path.join(tmp, "real.pdf"))
            os.symlink(
                os.path.join(tmp, "real.pdf"),
                os.path.join(tmp, "alias.pdf"),
            )
            paths, excluded = find_pdf_files_in_folder(tmp)
            names = [Path(p).name for p in paths]
            # 解決後のパスが同じため二重に読まない
            self.assertEqual(names, ["real.pdf"])
            self.assertEqual(excluded, [])

    def test_unreadable_folder_raises(self):
        from core.pdf_loader import (
            FolderNotReadableError,
            find_pdf_files_in_folder,
            load_folder_as_merged_document,
        )

        with tempfile.TemporaryDirectory() as tmp:
            _write_pdf(os.path.join(tmp, "a.pdf"))
            # root 実行では chmod 000 でも読めてしまうためモックで再現する
            with mock.patch.object(
                Path, "iterdir", side_effect=PermissionError("denied")
            ):
                with self.assertRaises(FolderNotReadableError):
                    find_pdf_files_in_folder(tmp)
                with self.assertRaises(FolderNotReadableError):
                    load_folder_as_merged_document(tmp)

    def test_missing_folder_returns_empty(self):
        from core.pdf_loader import find_pdf_files_in_folder

        paths, excluded = find_pdf_files_in_folder("/nonexistent/definitely_missing")
        self.assertEqual(paths, [])
        self.assertEqual(excluded, [])

    def test_huge_folder_enumeration_is_not_quadratic(self):
        """3万件のフォルダの列挙が二乗オーダーにならないこと。
        重複除去をリストの線形探索で行っていた旧実装では約25秒かかった
        （2万件で約11秒）。集合で判定する現行実装では約5秒。"""
        from core.pdf_loader import find_pdf_files_in_folder

        with tempfile.TemporaryDirectory() as tmp:
            for i in range(30000):
                fd = os.open(
                    os.path.join(tmp, f"doc{i:05d}.pdf"),
                    os.O_CREAT | os.O_WRONLY,
                )
                os.close(fd)
            start = time.time()
            paths, excluded = find_pdf_files_in_folder(tmp)
            elapsed = time.time() - start
            self.assertEqual(len(paths), 30000)
            self.assertLess(elapsed, 15)


class TestFolderLoadLimits(unittest.TestCase):
    def _make_folder(self, tmp, specs):
        for name, pages in specs:
            _write_pdf(os.path.join(tmp, name), pages)
        return tmp

    def test_file_count_limit(self):
        import core.pdf_loader as loader

        with tempfile.TemporaryDirectory() as tmp:
            self._make_folder(tmp, [("a.pdf", 1), ("b.pdf", 1), ("c.pdf", 1)])
            with mock.patch.object(loader, "MAX_FOLDER_FILES", 2):
                with self.assertRaises(loader.FolderLoadLimitError):
                    loader.load_folder_as_merged_document(tmp)

    def test_total_size_limit(self):
        import core.pdf_loader as loader

        with tempfile.TemporaryDirectory() as tmp:
            self._make_folder(tmp, [("a.pdf", 1), ("b.pdf", 1)])
            total = sum(
                os.path.getsize(os.path.join(tmp, n)) for n in ("a.pdf", "b.pdf")
            )
            with mock.patch.object(loader, "MAX_FOLDER_TOTAL_BYTES", total - 1):
                with self.assertRaises(loader.FolderLoadLimitError):
                    loader.load_folder_as_merged_document(tmp)

    def test_total_size_excludes_oversize_files(self):
        # 移植時の欠陥修正の回帰：1ファイル上限でスキップされるファイルの
        # サイズを合計に入れてしまうと、巨大ファイル1件があるだけで他の
        # 小さいファイルまで全体拒否になってしまう（例：101MB＋90MB×5件
        # ＝551MB で全体拒否）。合計にはスキップされるファイルのサイズを
        # 含めないこと。
        import core.pdf_loader as loader

        with tempfile.TemporaryDirectory() as tmp:
            names = ["a.pdf", "b.pdf", "c.pdf", "d.pdf", "e.pdf", "f.pdf"]
            self._make_folder(
                tmp, [("a.pdf", 1)] + [(n, 20) for n in names[1:]]
            )
            size_a = os.path.getsize(os.path.join(tmp, "a.pdf"))
            total_all = sum(
                os.path.getsize(os.path.join(tmp, n)) for n in names
            )
            with mock.patch.object(
                loader, "MAX_FOLDER_FILE_BYTES", size_a + 10
            ), mock.patch.object(
                loader, "MAX_FOLDER_TOTAL_BYTES", total_all - 1
            ):
                doc, manifest, skipped = loader.load_folder_as_merged_document(tmp)
            try:
                self.assertIsNotNone(doc)
                self.assertEqual(len(doc), 1)
                self.assertEqual([m[0] for m in manifest], ["a.pdf"])
                self.assertEqual(len(skipped), 5)
                for name, reason in skipped:
                    self.assertIn("too large", reason)
            finally:
                if doc is not None:
                    doc.close()

    def test_oversize_file_skipped_others_load(self):
        import core.pdf_loader as loader

        with tempfile.TemporaryDirectory() as tmp:
            self._make_folder(tmp, [("a.pdf", 1), ("b.pdf", 20)])
            size_a = os.path.getsize(os.path.join(tmp, "a.pdf"))
            size_b = os.path.getsize(os.path.join(tmp, "b.pdf"))
            self.assertLess(size_a, size_b)
            with mock.patch.object(
                loader, "MAX_FOLDER_FILE_BYTES", size_a + 10
            ):
                doc, manifest, skipped = loader.load_folder_as_merged_document(tmp)
            try:
                self.assertIsNotNone(doc)
                self.assertEqual(len(doc), 1)
                self.assertEqual([m[0] for m in manifest], ["a.pdf"])
                self.assertEqual(len(skipped), 1)
                self.assertEqual(skipped[0][0], "b.pdf")
                self.assertIn("too large", skipped[0][1])
            finally:
                if doc is not None:
                    doc.close()

    def test_total_page_limit(self):
        import core.pdf_loader as loader

        with tempfile.TemporaryDirectory() as tmp:
            self._make_folder(tmp, [("a.pdf", 2), ("b.pdf", 1)])
            with mock.patch.object(loader, "MAX_FOLDER_TOTAL_PAGES", 2):
                doc, manifest, skipped = loader.load_folder_as_merged_document(tmp)
            try:
                self.assertIsNotNone(doc)
                self.assertEqual(len(doc), 2)
                self.assertEqual([m[0] for m in manifest], ["a.pdf"])
                self.assertEqual(len(skipped), 1)
                self.assertEqual(skipped[0][0], "b.pdf")
                self.assertIn("page limit", skipped[0][1])
            finally:
                if doc is not None:
                    doc.close()

    def test_outside_symlink_reported_in_skipped(self):
        import core.pdf_loader as loader

        with tempfile.TemporaryDirectory() as tmp:
            outside = os.path.join(tmp, "outside")
            os.mkdir(outside)
            _write_pdf(os.path.join(outside, "secret.pdf"))
            folder = os.path.join(tmp, "docs")
            os.mkdir(folder)
            _write_pdf(os.path.join(folder, "real.pdf"))
            os.symlink(
                os.path.join(outside, "secret.pdf"),
                os.path.join(folder, "link_out.pdf"),
            )
            doc, manifest, skipped = loader.load_folder_as_merged_document(folder)
            try:
                self.assertIsNotNone(doc)
                self.assertEqual(len(doc), 1)
                self.assertEqual(len(skipped), 1)
                self.assertEqual(skipped[0][0], "link_out.pdf")
            finally:
                if doc is not None:
                    doc.close()

    def test_progress_callback_and_cancel(self):
        import core.pdf_loader as loader

        with tempfile.TemporaryDirectory() as tmp:
            self._make_folder(tmp, [("a.pdf", 1), ("b.pdf", 1), ("c.pdf", 1)])
            calls = []

            def _progress(done, total, pages):
                calls.append((done, total, pages))
                return done < 1  # 1件目が終わった時点でキャンセル

            with self.assertRaises(loader.FolderLoadCancelled):
                loader.load_folder_as_merged_document(
                    tmp, progress_callback=_progress
                )
            self.assertEqual(calls[0], (0, 3, 0))
            self.assertEqual(calls[-1][0], 1)

    def test_progress_callback_receives_all_files(self):
        import core.pdf_loader as loader

        with tempfile.TemporaryDirectory() as tmp:
            self._make_folder(tmp, [("a.pdf", 1), ("b.pdf", 2)])
            calls = []

            def _progress(done, total, pages):
                calls.append((done, total, pages))
                return True

            doc, manifest, skipped = loader.load_folder_as_merged_document(
                tmp, progress_callback=_progress
            )
            try:
                self.assertEqual(calls[0], (0, 2, 0))
                self.assertEqual(calls[-1], (2, 2, 3))
                self.assertEqual(len(doc), 3)
            finally:
                if doc is not None:
                    doc.close()


class TestFolderLoadCallerHandling(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _make_window(self):
        from ui.main_window import MainWindow

        win = MainWindow()
        self.addCleanup(win.close)
        return win

    def test_unreadable_folder_shows_warning_without_crash(self):
        from core.pdf_loader import FolderNotReadableError

        win = self._make_window()
        with mock.patch(
            "ui.main_window.load_folder_as_merged_document",
            side_effect=FolderNotReadableError("フォルダを開けませんでした"),
        ), mock.patch("ui.main_window.QMessageBox") as mock_box:
            win._load_folder_as_book("/nonexistent/folder")
        mock_box.warning.assert_called_once()
        self.assertIn("フォルダを開けませんでした", mock_box.warning.call_args[0][2])

    def test_limit_error_shows_warning_without_crash(self):
        from core.pdf_loader import FolderLoadLimitError

        win = self._make_window()
        with mock.patch(
            "ui.main_window.load_folder_as_merged_document",
            side_effect=FolderLoadLimitError("上限を超えています"),
        ), mock.patch("ui.main_window.QMessageBox") as mock_box:
            win._load_folder_as_book("/tmp")
        mock_box.warning.assert_called_once()
        self.assertIn("上限を超えています", mock_box.warning.call_args[0][2])

    def test_cancel_is_silent(self):
        from core.pdf_loader import FolderLoadCancelled

        win = self._make_window()
        with mock.patch(
            "ui.main_window.load_folder_as_merged_document",
            side_effect=FolderLoadCancelled(),
        ), mock.patch("ui.main_window.QMessageBox") as mock_box:
            win._load_folder_as_book("/tmp")
        mock_box.warning.assert_not_called()
        mock_box.critical.assert_not_called()

    def test_cancel_button_aborts_real_load_and_opens_nothing(self):
        """実ダイアログ＋実ローダーの統合: キャンセルで読み込みが中断し、
        文書が開かれないこと。ボタンのクリックは cancel() スロットと
        等価のため、2回目の setValue で cancel() を呼んで再現する。"""
        from PyQt6.QtWidgets import QProgressDialog

        win = self._make_window()

        class _CancelDialog(QProgressDialog):
            calls = 0

            def setValue(self, value):
                super().setValue(value)
                _CancelDialog.calls += 1
                if _CancelDialog.calls == 2:
                    self.cancel()

        with tempfile.TemporaryDirectory() as tmp:
            for name in ("a.pdf", "b.pdf", "c.pdf"):
                _write_pdf(os.path.join(tmp, name), 1)
            _CancelDialog.calls = 0
            with mock.patch(
                "ui.main_window.QProgressDialog", _CancelDialog
            ), mock.patch("ui.main_window.QMessageBox") as mock_box:
                win._load_folder_as_book(tmp)
            self.assertEqual(_CancelDialog.calls, 2)
            self.assertIsNone(win.viewer.current_pdf)
            # 警告も選択ダイアログも出ていない（読み込み完了に至っていない）
            mock_box.warning.assert_not_called()
            mock_box.critical.assert_not_called()
            mock_box.assert_not_called()

    def test_slow_load_cancel_is_processed(self):
        """遅い読み込み中にキャンセルが処理されること。実ダイアログ＋実
        ローダー＋実 impl で、タイマーによる cancel() が読み込み中に
        届き、読み込みが中断して文書が開かれないこと。モーダルの
        QProgressDialog は setValue() のたびにイベントを処理するため、
        同期読み込み中でも表示タイマーとキャンセルボタンが動く。
        読みを遅くしてあるため、タイミングは機械の速さに依存しない。"""
        from pathlib import Path as _Path

        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QProgressDialog

        win = self._make_window()
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(20):
                _write_pdf(os.path.join(tmp, f"doc{i:02d}.pdf"), 1)
            real_read = _Path.read_bytes

            def _slow_read(self):
                time.sleep(0.05)
                return real_read(self)

            fired = []

            def _cancel():
                fired.append(True)
                for widget in QApplication.topLevelWidgets():
                    if isinstance(widget, QProgressDialog):
                        widget.cancel()

            QTimer.singleShot(300, _cancel)
            with mock.patch.object(
                _Path, "read_bytes", _slow_read
            ), mock.patch("ui.main_window.QMessageBox") as mock_box:
                win._load_folder_as_book(tmp)
            self.assertEqual(fired, [True])
            self.assertIsNone(win.viewer.current_pdf)
            # 警告も選択ダイアログも出ていない（読み込み完了に至っていない）
            mock_box.warning.assert_not_called()
            mock_box.critical.assert_not_called()
            mock_box.assert_not_called()

    def test_multi_folder_drop_emits_all_folders(self):
        win = self._make_window()
        received = []
        try:
            win.viewer.folderDroppedOnViewer.disconnect()
        except Exception:
            pass
        win.viewer.folderDroppedOnViewer.connect(received.append)
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(td1), QUrl.fromLocalFile(td2)])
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
            self.assertEqual(
                [Path(p) for p in received], [Path(td1), Path(td2)])


if __name__ == "__main__":
    unittest.main()
