# -*- coding: utf-8 -*-
"""スレッド例外フックのテスト。

secure_local_pdf_editor.pyw の _global_exception_hook /
_threading_exception_hook が、メインスレッドの例外は直接ダイアログで、
ワーカースレッドの例外は pyqtSignal の橋渡し（_ErrorDialogBridge）経由で
表示することを確かめる。旧形の QTimer.singleShot(0, app, lambda...)
は PyQt6 6.12.1 には 3引数形がなく TypeError になるため使えない。
"""
import importlib.util
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_THIS_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _THIS_DIR.parent if (_THIS_DIR.name == "tests" or not (_THIS_DIR / "core").is_dir()) else _THIS_DIR
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))


def _load_entry_module():
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader(
        "secure_local_pdf_editor", str(_ROOT_DIR / "secure_local_pdf_editor.pyw")
    )
    spec = importlib.util.spec_from_loader("secure_local_pdf_editor", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class TestThreadExceptionHook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])
        cls.mod = _load_entry_module()
        # main() と同じく、メインスレッドでブリッジを生成する
        cls.mod._error_bridge = cls.mod._ErrorDialogBridge()

    @classmethod
    def tearDownClass(cls):
        cls.mod._error_bridge = None

    def _pump_until(self, predicate, timeout_sec=5.0):
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            self._app.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        self._app.processEvents()
        return predicate()

    def test_main_thread_exception_shows_dialog_directly(self):
        with mock.patch.object(self.mod.QMessageBox, "critical") as critical:
            try:
                raise ValueError("main boom")
            except ValueError:
                self.mod._global_exception_hook(*sys.exc_info())
            self.assertEqual(critical.call_count, 1)
            self.assertIn("main boom", critical.call_args.args[2])

    def test_worker_thread_exception_shows_dialog_via_signal(self):
        errors = []
        with mock.patch.object(self.mod.QMessageBox, "critical") as critical:
            def run_in_worker():
                try:
                    try:
                        raise RuntimeError("worker boom")
                    except RuntimeError:
                        exc_type, exc_value, exc_tb = sys.exc_info()
                        self.mod._threading_exception_hook(
                            SimpleNamespace(
                                exc_type=exc_type,
                                exc_value=exc_value,
                                exc_traceback=exc_tb,
                                thread=threading.current_thread(),
                            )
                        )
                except Exception as e:  # noqa: BLE001 - フック内の例外を記録する
                    errors.append(e)

            worker = threading.Thread(target=run_in_worker)
            worker.start()
            worker.join(timeout=5.0)
            self.assertFalse(worker.is_alive())
            # シグナルはキュー経由のため、メインのイベントループを回して届ける
            shown = self._pump_until(lambda: critical.call_count >= 1)
            self.assertTrue(shown, "ワーカースレッドの例外でダイアログが出なかった")
            self.assertEqual(critical.call_count, 1)
            self.assertIn("worker boom", critical.call_args.args[2])
        self.assertEqual(errors, [], "フックの中で例外が出た: %r" % (errors,))

    def test_worker_thread_without_bridge_does_not_raise(self):
        errors = []
        old_bridge = self.mod._error_bridge
        self.mod._error_bridge = None
        try:
            with mock.patch.object(self.mod.QMessageBox, "critical") as critical:
                def run_in_worker():
                    try:
                        try:
                            raise RuntimeError("no bridge boom")
                        except RuntimeError:
                            exc_type, exc_value, exc_tb = sys.exc_info()
                            self.mod._threading_exception_hook(
                                SimpleNamespace(
                                    exc_type=exc_type,
                                    exc_value=exc_value,
                                    exc_traceback=exc_tb,
                                    thread=threading.current_thread(),
                                )
                            )
                    except Exception as e:  # noqa: BLE001
                        errors.append(e)

                worker = threading.Thread(target=run_in_worker)
                worker.start()
                worker.join(timeout=5.0)
                self.assertFalse(worker.is_alive())
                self._app.processEvents()
                critical.assert_not_called()
        finally:
            self.mod._error_bridge = old_bridge
        self.assertEqual(errors, [], "フックの中で例外が出た: %r" % (errors,))

    def test_bridge_belongs_to_main_thread(self):
        bridge = self.mod._error_bridge
        self.assertIsNotNone(bridge)
        self.assertIs(bridge.thread(), self._app.thread())

    def test_old_singleShot_three_arg_form_raises_typeerror(self):
        """旧形がこの PyQt6 では TypeError になることの記録。

        _global_exception_hook が旧形のままだったら、ワーカースレッドの
        例外でフック自体が TypeError になりダイアログが出ない。
        """
        from PyQt6.QtCore import QTimer

        with self.assertRaises(TypeError):
            QTimer.singleShot(0, self._app, lambda: None)


if __name__ == "__main__":
    unittest.main()
