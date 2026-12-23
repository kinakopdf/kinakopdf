# -*- coding: utf-8 -*-
"""スレッド例外フックの単体テスト。

secure_local_pdf_editor.pyw の例外フックが、メインスレッドの例外は
直接、ワーカースレッドの例外は pyqtSignal の橋渡し（_ErrorDialogBridge）
経由でダイアログ表示することを確かめる。

背景：旧版はワーカースレッド側で QTimer.singleShot(0, app, lambda...)
の 3引数形を使っていたが、PyQt6 6.12.1 にはその形がなくフックの中で
TypeError になり、エラーダイアログが出なかった。pyqtSignal の橋渡し
だけが動く（国会図書館版 8a6e45f で実測）。
"""
import importlib.machinery
import importlib.util
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# tests/ サブフォルダから直接実行された場合でもプロジェクトルートを import 可能にする
_THIS_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _THIS_DIR.parent if (_THIS_DIR.name == "tests" or not (_THIS_DIR / "core").is_dir()) else _THIS_DIR
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from PyQt6.QtWidgets import QApplication  # noqa: E402


def _load_main_module():
    # .pyw は importlib の既定の対象外のためローダーを明示する
    loader = importlib.machinery.SourceFileLoader(
        "secure_local_pdf_editor", str(_ROOT_DIR / "secure_local_pdf_editor.pyw")
    )
    spec = importlib.util.spec_from_loader("secure_local_pdf_editor", loader)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestThreadExceptionHook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _load_main_module()
        cls.app = QApplication.instance()
        if cls.app is None:
            cls.app = QApplication(sys.argv)
        # main() が作るのと同じ橋渡しを、メインスレッド所属で作る
        cls._prev_bridge = cls.module._error_bridge
        cls.module._error_bridge = cls.module._ErrorDialogBridge()
        cls._prev_thread_hook = threading.excepthook
        threading.excepthook = cls.module._threading_exception_hook

    @classmethod
    def tearDownClass(cls):
        threading.excepthook = cls._prev_thread_hook
        cls.module._error_bridge = cls._prev_bridge

    def test_main_thread_exception_shows_dialog_directly(self):
        """メインスレッドの例外はフックから直接ダイアログが出る"""
        calls = []

        def fake_critical(parent, title, message):
            calls.append((threading.current_thread(), message))

        with mock.patch.object(self.module.QMessageBox, "critical", side_effect=fake_critical):
            self.module._global_exception_hook(
                ValueError, ValueError("main boom"), None
            )
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0][0], threading.main_thread())
        self.assertIn("main boom", calls[0][1])

    def test_worker_thread_exception_shows_dialog_via_signal(self):
        """ワーカースレッドの未処理例外はシグナル経由でメインスレッドの
        ダイアログが出る。TypeError が出てはいけない。"""
        calls = []
        stderr_lines = []

        def fake_critical(parent, title, message):
            calls.append((threading.current_thread(), message))

        class _CaptureStderr:
            def write(self, text):
                stderr_lines.append(text)

            def flush(self):
                pass

        def boom():
            raise RuntimeError("worker boom")

        old_stderr = sys.stderr
        sys.stderr = _CaptureStderr()
        try:
            with mock.patch.object(
                self.module.QMessageBox, "critical", side_effect=fake_critical
            ):
                worker = threading.Thread(target=boom, name="hook-test-worker")
                worker.start()
                worker.join(timeout=10)
                self.assertFalse(worker.is_alive())
                # キューに入ったシグナルをメインスレッドで処理する
                deadline = time.monotonic() + 5.0
                while not calls and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.05)
                self.app.processEvents()
        finally:
            sys.stderr = old_stderr

        self.assertEqual(len(calls), 1)
        # ダイアログはメインスレッドで出ていること
        self.assertIs(calls[0][0], threading.main_thread())
        self.assertIn("worker boom", calls[0][1])
        # フックの中で TypeError が起きていたらダイアログは出ないうえ、
        # スレッドのエラー報告に TypeError が残る
        self.assertNotIn("TypeError", "".join(stderr_lines))

    def test_bridge_belongs_to_main_thread(self):
        """橋渡しはメインスレッド所属で、シグナルがキュー経由になること"""
        bridge = self.module._error_bridge
        self.assertIsNotNone(bridge)
        self.assertEqual(bridge.thread(), self.app.thread())


if __name__ == "__main__":
    unittest.main()
