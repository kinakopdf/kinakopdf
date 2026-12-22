# -*- coding: utf-8 -*-
"""監査 U2（モデル欠落時の無断ダウンロード＋キャンセル不能）の統合後の回帰テスト。

統合後の設計（origin の Yes/No 標準ダイアログ＋ローカルの安全網・
モデル間キャンセル・キャッシュ権限を組み合わせたもの）を検証する。

- 確認ダイアログは ui/ocr_model_confirm.confirm_model_download
  （QMessageBox.question の Yes/No 標準ボタン。カスタムボタンの
  exec() 戻り値の罠が構造上起きない）。
- _ensure_engine は download_confirmed=True の場合だけモデル取得を
  行い、承認なしに取得が必要な場合は ModelDownloadConfirmationRequired
  で止める（安全網）。モデル1件ごとにキャンセルを確認する。
- 実際のネットワークダウンロードは発生させない。model_download / ocr は
  スタブに置き換える。確認ダイアログは QMessageBox.question の
  モックに加え、本物のダイアログを使ったテストも行う。
"""
import hashlib
import os
import sys
import tempfile
import threading
import types
import unittest
from importlib.util import find_spec
from pathlib import Path

from PyQt6.QtWidgets import QApplication, QMessageBox

from core import ndl_ocr


def _content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FakeModelDownload(types.ModuleType):
    """model_download のスタブ。get_model_path は「取得」を記録するだけ。"""

    def __init__(self, tmp: Path):
        super().__init__("model_download")
        self.tmp = tmp
        self.cache_dir = tmp / "cache"
        self.download_calls = []
        self.on_download = None
        self.MODEL_BASE_URL = (
            "https://lab.ndl.go.jp/dataset/ndlocr-lite/onnx/v2/"
        )
        self.MODELS = {
            "det_weights": ("deim.onnx", _content_hash(b"model-deim")),
            "rec_weights30": ("parseq30.onnx", _content_hash(b"model-30")),
            "rec_weights50": ("parseq50.onnx", _content_hash(b"model-50")),
            "rec_weights": ("parseq100.onnx", _content_hash(b"model-100")),
        }

    def model_cache_dir(self):
        return self.cache_dir

    def get_model_path(self, filename, expected_hash, bundled_dir):
        bundled = Path(bundled_dir) / filename
        if bundled.is_file():
            return str(bundled)
        self.download_calls.append(filename)
        if self.on_download is not None:
            self.on_download(filename)
        dest = self.cache_dir / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"downloaded:" + filename.encode())
        return str(dest)


class _NdlStubsMixin:
    """model_download / ocr のスタブ差し替えと後片付け。"""

    def _install_stubs(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.base_dir = self.tmp / "base"
        (self.base_dir / "model").mkdir(parents=True)
        self.fake_dl = _FakeModelDownload(self.tmp)
        self._orig_dl = sys.modules.get("model_download")
        sys.modules["model_download"] = self.fake_dl

        fake_ocr = types.ModuleType("ocr")
        fake_ocr.__file__ = str(self.tmp / "ocr.py")
        fake_ocr.get_detector = lambda args: object()
        fake_ocr.get_recognizer = lambda args, weights_path=None: object()
        fake_ocr._run_ocr_on_image_array = (
            lambda *a, **k: {"json_lines": []}
        )
        self._orig_ocr = sys.modules.get("ocr")
        sys.modules["ocr"] = fake_ocr

        self._orig_base_dir = ndl_ocr._ndl_base_dir
        ndl_ocr._ndl_base_dir = lambda: self.base_dir
        self._orig_engine = ndl_ocr._ENGINE
        ndl_ocr._ENGINE = None
        self._orig_thread = ndl_ocr._load_thread
        self._orig_error = ndl_ocr._load_error
        ndl_ocr._load_thread = None
        ndl_ocr._load_error = None

    def _remove_stubs(self):
        thread = ndl_ocr._load_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        ndl_ocr._load_thread = self._orig_thread
        ndl_ocr._load_error = self._orig_error
        ndl_ocr._ENGINE = self._orig_engine
        ndl_ocr._ndl_base_dir = self._orig_base_dir
        if self._orig_ocr is None:
            sys.modules.pop("ocr", None)
        else:
            sys.modules["ocr"] = self._orig_ocr
        if self._orig_dl is None:
            sys.modules.pop("model_download", None)
        else:
            sys.modules["model_download"] = self._orig_dl
        self._tmp.cleanup()

    def _write_cache(self, filename, data: bytes):
        cache = self.fake_dl.cache_dir
        cache.mkdir(parents=True, exist_ok=True)
        (cache / filename).write_bytes(data)

    def _write_bundled(self, filename):
        (self.base_dir / "model" / filename).write_bytes(b"bundled")


class TestEnsureEngineConfirmation(_NdlStubsMixin, unittest.TestCase):
    """安全網とモデル間キャンセル（統合後の _ensure_engine）。"""

    def setUp(self):
        self._install_stubs()

    def tearDown(self):
        self._remove_stubs()

    def test_unconfirmed_download_raises_and_downloads_nothing(self):
        with self.assertRaises(
                ndl_ocr.ModelDownloadConfirmationRequired) as ctx:
            ndl_ocr._ensure_engine(download_confirmed=False)
        self.assertEqual(len(ctx.exception.missing), 4)
        self.assertEqual(self.fake_dl.download_calls, [])

    def test_confirmed_download_fetches_only_missing(self):
        self._write_bundled("deim.onnx")
        engine = ndl_ocr._ensure_engine(download_confirmed=True)
        self.assertEqual(len(engine), 4)
        self.assertNotIn("deim.onnx", self.fake_dl.download_calls)
        self.assertEqual(len(self.fake_dl.download_calls), 3)

    def test_no_download_needed_when_everything_present(self):
        for filename, _ in self.fake_dl.MODELS.values():
            self._write_bundled(filename)
        engine = ndl_ocr._ensure_engine(download_confirmed=False)
        self.assertEqual(len(engine), 4)
        self.assertEqual(self.fake_dl.download_calls, [])

    def test_cancel_before_prepare_downloads_nothing(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(ndl_ocr.EngineLoadCancelled):
            ndl_ocr._ensure_engine(
                cancel_event=cancel, download_confirmed=True
            )
        self.assertEqual(self.fake_dl.download_calls, [])

    def test_cancel_between_models_stops_next_download(self):
        cancel = threading.Event()

        def _on_first_download(_filename):
            cancel.set()

        self.fake_dl.on_download = _on_first_download
        with self.assertRaises(ndl_ocr.EngineLoadCancelled):
            ndl_ocr._ensure_engine(
                cancel_event=cancel, download_confirmed=True
            )
        # 1件目の取得は始まってしまったが、2件目以降には進まない
        self.assertEqual(len(self.fake_dl.download_calls), 1)

    def test_base_dir_failure_raises_confirmation_required(self):
        """監査 R2 B-2：_ndl_base_dir() が分からない場合は止める。

        missing_model_info() が例外を送出するため、_ensure_engine
        の外側の except が発火して ModelDownloadConfirmationRequired
        (None) になる。ダウンロードは発生しない。
        """
        from unittest import mock

        with mock.patch.object(
                ndl_ocr, "_ndl_base_dir",
                side_effect=RuntimeError("base dir boom")):
            with self.assertRaises(
                    ndl_ocr.ModelDownloadConfirmationRequired) as ctx:
                ndl_ocr._ensure_engine(download_confirmed=False)
        self.assertIsNone(ctx.exception.info)
        self.assertEqual(ctx.exception.missing, [])
        self.assertEqual(self.fake_dl.download_calls, [])

    def test_cache_dir_failure_raises_confirmation_required(self):
        """監査 R2 B-2：model_cache_dir() の失敗でも外側 except が発火する。

        Quick の「外側の except は実質的に発火しない」は、握りつぶ
        される2経路（import 失敗・_ndl_base_dir 失敗）について正しい
        が、キャッシュ判定の失敗は以前からここで止められていた。
        """
        from unittest import mock

        with mock.patch.object(
                self.fake_dl, "model_cache_dir",
                side_effect=RuntimeError("cache dir boom")):
            with self.assertRaises(
                    ndl_ocr.ModelDownloadConfirmationRequired) as ctx:
                ndl_ocr._ensure_engine(download_confirmed=False)
        self.assertIsNone(ctx.exception.info)
        self.assertEqual(self.fake_dl.download_calls, [])

    def test_import_failure_raises_runtime_error_without_download(self):
        """監査 R2 B-2：model_download が読めない場合の裏取り。

        missing_model_info() は None を返す（ライブラリ自体がなけれ
        ばダウンロードは発生しない）が、_ensure_engine は後続の
        _load_engine_sync で RuntimeError になり、確認なしのダウン
        ロードは起きない。Quick の「実害には至らない」が正しいこと
        の証拠。ModelDownloadConfirmationRequired にはならない
        （外側 except はこの経路では発火しない）。
        """
        from unittest import mock

        with mock.patch.dict(sys.modules, {"model_download": None}):
            self.assertIsNone(ndl_ocr.missing_model_info())
            with self.assertRaises(RuntimeError) as ctx:
                ndl_ocr._ensure_engine(download_confirmed=False)
        self.assertIn("NDLOCR-Lite", str(ctx.exception))
        self.assertEqual(self.fake_dl.download_calls, [])


class TestConfirmDialog(unittest.TestCase):
    """確認ダイアログ（ui/ocr_model_confirm）の判定と fail-closed。"""

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        from unittest import mock

        import core.ocr_engine as ocr_engine

        # ファイル名ごとの概算サイズ表示のため、model_download も差し替える
        fake_dl = types.ModuleType("model_download")
        fake_dl.MODELS = {
            "det_weights": ("det.onnx", "hash-det"),
            "rec_weights": ("rec.onnx", "hash-rec"),
        }
        self._orig_dl = sys.modules.get("model_download")
        sys.modules["model_download"] = fake_dl
        self._info = {
            "files": ["det.onnx", "rec.onnx"],
            "total_mb": 80,
            "url": "https://lab.ndl.go.jp/dataset/ndlocr-lite/onnx/v2/",
        }
        self._ready = mock.patch.object(
            ocr_engine, "engine_ready", return_value=False)
        self._missing = mock.patch.object(
            ocr_engine, "missing_model_info", return_value=self._info)
        self._ready.start()
        self._missing.start()

    def tearDown(self):
        self._missing.stop()
        self._ready.stop()
        if self._orig_dl is None:
            sys.modules.pop("model_download", None)
        else:
            sys.modules["model_download"] = self._orig_dl

    def _confirm(self):
        from ui.ocr_model_confirm import confirm_model_download

        return confirm_model_download

    def test_dialog_shows_host_sizes_and_no_cancel_note(self):
        from unittest import mock

        confirm = self._confirm()
        with mock.patch.object(
                QMessageBox, "question",
                return_value=QMessageBox.StandardButton.Yes) as q:
            self.assertTrue(confirm(None))
        text = q.call_args.args[2]
        self.assertIn("lab.ndl.go.jp", text)
        self.assertIn("det.onnx", text)
        self.assertIn("約39MB", text)
        self.assertIn("約41MB", text)
        self.assertIn("合計 約80MB", text)
        self.assertIn("止まりません", text)
        self.assertIn("送られることはありません", text)
        # 既定のボタンは「No」（誤って承認しない）
        self.assertIs(
            q.call_args.args[4], QMessageBox.StandardButton.No)

    def test_dialog_no_returns_false(self):
        from unittest import mock

        confirm = self._confirm()
        with mock.patch.object(
                QMessageBox, "question",
                return_value=QMessageBox.StandardButton.No):
            self.assertFalse(confirm(None))

    def test_no_confirm_when_engine_ready(self):
        from unittest import mock

        import core.ocr_engine as ocr_engine

        confirm = self._confirm()
        # setUp のパッチは止めず、内側のパッチで上書きする
        # （止めると tearDown で二重 stop になるため）。
        with mock.patch.object(
                ocr_engine, "engine_ready", return_value=True):
            with mock.patch.object(QMessageBox, "question") as q:
                self.assertTrue(confirm(None))
                q.assert_not_called()

    def test_no_confirm_when_nothing_missing(self):
        from unittest import mock

        import core.ocr_engine as ocr_engine

        confirm = self._confirm()
        with mock.patch.object(
                ocr_engine, "missing_model_info", return_value=None):
            with mock.patch.object(QMessageBox, "question") as q:
                self.assertTrue(confirm(None))
                q.assert_not_called()

    def test_engine_ready_error_fails_closed(self):
        from unittest import mock

        import core.ocr_engine as ocr_engine

        confirm = self._confirm()
        with mock.patch.object(
                ocr_engine, "engine_ready",
                side_effect=RuntimeError("boom")):
            with mock.patch.object(QMessageBox, "question") as q:
                self.assertFalse(confirm(None))
                q.assert_not_called()

    def test_missing_info_error_fails_closed(self):
        from unittest import mock

        import core.ocr_engine as ocr_engine

        confirm = self._confirm()
        with mock.patch.object(
                ocr_engine, "missing_model_info",
                side_effect=RuntimeError("boom")):
            with mock.patch.object(QMessageBox, "question") as q:
                self.assertFalse(confirm(None))
                q.assert_not_called()

    def test_import_error_fails_closed(self):
        from unittest import mock

        confirm = self._confirm()
        with mock.patch.dict(sys.modules, {"core.ocr_engine": None}):
            with mock.patch.object(QMessageBox, "question") as q:
                self.assertFalse(confirm(None))
                q.assert_not_called()


class TestConfirmDialogRealMessageBox(unittest.TestCase):
    """本物の QMessageBox.question を使った確認ダイアログのテスト。

    モックだけでは本物の Qt の挙動（標準ボタンの既定・Esc・×での閉じ）を
    検証できないため、QTimer でダイアログが開くのを待って操作する方式で
    本物を使う。実際のダウンロードは発生しない（確認ダイアログを出すだけ）。
    標準ボタンは表示言語に依存するため、操作はボタン文字列ではなく
    StandardButton の役割で指定する。
    """

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])
        # 先行するテストが QThreadPool に残したワーカーがあれば、
        # モーダルダイアログを開く前に完了を待つ（念のため）。
        from PyQt6.QtCore import QThreadPool

        QThreadPool.globalInstance().waitForDone(5000)
        cls._app.processEvents()

    def setUp(self):
        from unittest import mock

        import core.ocr_engine as ocr_engine

        fake_dl = types.ModuleType("model_download")
        fake_dl.MODELS = {
            "det_weights": ("det.onnx", "hash-det"),
            "rec_weights": ("rec.onnx", "hash-rec"),
        }
        self._orig_dl = sys.modules.get("model_download")
        sys.modules["model_download"] = fake_dl
        info = {
            "files": ["det.onnx", "rec.onnx"],
            "total_mb": 80,
            "url": "https://lab.ndl.go.jp/dataset/ndlocr-lite/onnx/v2/",
        }
        self._ready = mock.patch.object(
            ocr_engine, "engine_ready", return_value=False)
        self._missing = mock.patch.object(
            ocr_engine, "missing_model_info", return_value=info)
        self._ready.start()
        self._missing.start()

    def tearDown(self):
        self._missing.stop()
        self._ready.stop()
        if self._orig_dl is None:
            sys.modules.pop("model_download", None)
        else:
            sys.modules["model_download"] = self._orig_dl

    def _run_dialog(self, action):
        """action(activeModalWidget) を QTimer で実行してからダイアログを出す。"""
        from PyQt6.QtCore import QTimer

        from ui.ocr_model_confirm import confirm_model_download

        def _cb():
            widget = QApplication.instance().activeModalWidget()
            self.assertIsInstance(widget, QMessageBox)
            action(widget)

        QTimer.singleShot(150, _cb)
        return confirm_model_download(None)

    def test_real_dialog_yes_returns_true(self):
        def _action(widget):
            widget.button(QMessageBox.StandardButton.Yes).click()

        self.assertIs(self._run_dialog(_action), True)

    def test_real_dialog_no_returns_false(self):
        def _action(widget):
            widget.button(QMessageBox.StandardButton.No).click()

        self.assertIs(self._run_dialog(_action), False)

    def test_real_dialog_escape_returns_false(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        def _action(widget):
            QTest.keyClick(widget, Qt.Key.Key_Escape)

        self.assertIs(self._run_dialog(_action), False)

    def test_real_dialog_close_returns_false(self):
        def _action(widget):
            widget.close()

        self.assertIs(self._run_dialog(_action), False)

    def test_real_dialog_default_is_no(self):
        # 既定のボタンは「No」（誤って承認しない）。
        # なお QMessageBox.question（静的関数）では escapeButton() は
        # None になる（Qt の仕様）が、Esc を押すとダイアログは閉じて
        # 戻り値は No になること（＝False になること）は別テスト
        # test_real_dialog_escape_returns_false で確認している。
        captured = {}

        def _action(widget):
            captured["default_is_no"] = (
                widget.defaultButton()
                is widget.button(QMessageBox.StandardButton.No))
            captured["text"] = widget.text()
            widget.button(QMessageBox.StandardButton.No).click()

        self.assertIs(self._run_dialog(_action), False)
        self.assertTrue(captured["default_is_no"])
        self.assertIn("lab.ndl.go.jp", captured["text"])
        self.assertIn("det.onnx", captured["text"])
        self.assertIn("約80MB", captured["text"])


@unittest.skipUnless(find_spec("numpy"), "numpy がない環境ではスキップ")
class TestBatchConfirmation(_NdlStubsMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._install_stubs()

    def tearDown(self):
        self._remove_stubs()

    def test_batch_without_confirmation_raises_and_downloads_nothing(self):
        from PyQt6.QtGui import QImage

        qimg = QImage(200, 100, QImage.Format.Format_RGB32)
        qimg.fill(0xFFFFFFFF)
        with self.assertRaises(ndl_ocr.ModelDownloadConfirmationRequired):
            ndl_ocr.run_ndl_ocr_batch_on_qimages(
                [qimg], download_confirmed=False
            )
        self.assertEqual(self.fake_dl.download_calls, [])

    def test_batch_with_confirmation_runs(self):
        from PyQt6.QtGui import QImage

        qimg = QImage(200, 100, QImage.Format.Format_RGB32)
        qimg.fill(0xFFFFFFFF)
        results = ndl_ocr.run_ndl_ocr_batch_on_qimages(
            [qimg], download_confirmed=True
        )
        self.assertEqual(results, [[]])
        self.assertEqual(len(self.fake_dl.download_calls), 4)


class TestCacheDirPermission(_NdlStubsMixin, unittest.TestCase):
    def setUp(self):
        self._install_stubs()

    def tearDown(self):
        self._remove_stubs()

    @unittest.skipIf(os.name == "nt", "Windows では Unix 権限の意味がない")
    def test_cache_dir_created_with_0700(self):
        cache = self.fake_dl.cache_dir
        ndl_ocr._prepare_model_cache_dir()
        self.assertTrue(cache.is_dir())
        self.assertEqual(oct(cache.stat().st_mode & 0o777), "0o700")

    @unittest.skipIf(os.name == "nt", "Windows では Unix 権限の意味がない")
    def test_existing_loose_cache_dir_is_tightened(self):
        cache = self.fake_dl.cache_dir
        cache.mkdir(parents=True)
        os.chmod(cache, 0o755)
        ndl_ocr._prepare_model_cache_dir()
        self.assertEqual(oct(cache.stat().st_mode & 0o777), "0o700")


class TestRequirementsOcr(unittest.TestCase):
    def test_seven_libraries_listed(self):
        # 監査 B-1 の確認：新規ライブラリ7件は MIWA 承認済みで修正対象外。
        # ここでは requirements-ocr.txt の内容が監査の指摘どおりなことだけ確認する。
        req_path = Path(__file__).resolve().parent.parent / "requirements-ocr.txt"
        lines = [
            line.strip()
            for line in req_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        for name in (
            "numpy",
            "Pillow",
            "PyYAML",
            "lxml",
            "tqdm",
            "onnxruntime",
            "opencv-python-headless",
        ):
            self.assertIn(name, lines)


class TestOcrDialogPreCheck(unittest.TestCase):
    """OCRダイアログがワーカー起動の前に確認を済ませること。"""

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def test_test_ocr_declined_starts_no_worker(self):
        import fitz
        from types import SimpleNamespace
        from unittest import mock

        import ui.ocr_dialog as dlg_mod
        import ui.ocr_model_confirm as confirm_mod
        from ui.ocr_dialog import ScanCleanOcrDialog

        doc = fitz.open()
        doc.new_page(width=200, height=200)
        viewer = SimpleNamespace(current_pdf=doc, current_page_idx=0)
        dlg = ScanCleanOcrDialog(viewer)
        started = []
        orig_start = dlg_mod.QThreadPool.globalInstance().start
        try:
            with mock.patch.object(
                    confirm_mod, "confirm_model_download",
                    return_value=False):
                dlg_mod.QThreadPool.globalInstance().start = (
                    lambda worker: started.append(worker)
                )
                dlg._on_test_ocr_clicked()
            self.assertEqual(started, [])
            self.assertIn("中止", dlg.txt_ocr_preview.toPlainText())
        finally:
            dlg_mod.QThreadPool.globalInstance().start = orig_start
            dlg.close()
            doc.close()

    def test_test_ocr_accepted_passes_download_confirmed(self):
        import fitz
        from types import SimpleNamespace
        from unittest import mock

        import ui.ocr_dialog as dlg_mod
        import ui.ocr_model_confirm as confirm_mod
        from ui.ocr_dialog import ScanCleanOcrDialog

        doc = fitz.open()
        doc.new_page(width=200, height=200)
        viewer = SimpleNamespace(current_pdf=doc, current_page_idx=0)
        dlg = ScanCleanOcrDialog(viewer)
        started = []
        orig_start = dlg_mod.QThreadPool.globalInstance().start
        try:
            with mock.patch.object(
                    confirm_mod, "confirm_model_download",
                    return_value=True):
                dlg_mod.QThreadPool.globalInstance().start = (
                    lambda worker: started.append(worker)
                )
                dlg._on_test_ocr_clicked()
            self.assertEqual(len(started), 1)
            self.assertTrue(started[0].download_confirmed)
        finally:
            dlg_mod.QThreadPool.globalInstance().start = orig_start
            dlg.close()
            doc.close()


if __name__ == "__main__":
    unittest.main()
