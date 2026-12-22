# -*- coding: utf-8 -*-
"""範囲OCRのモデル不足時確認（監査 B-2 の迂回路）のテスト。

修正前は DirectViewerRegionOCRController.start_async_ocr_on_scene_rect
が確認なしで run_ocr_on_qimage を呼び、モデル欠落時に約151MBの
ダウンロードが確認なしで始まっていた。
"""
import sys
import unittest
from types import SimpleNamespace

import fitz
from PyQt6.QtCore import QRectF
from PyQt6.QtWidgets import QApplication, QWidget


class TestRegionOcrConfirm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _make_controller(self):
        from ui.region_ocr_ext import DirectViewerRegionOCRController

        doc = fitz.open()
        doc.new_page(width=612, height=792)
        main_window = QWidget()
        vp = QWidget()

        def scene_to_pdf(pt):
            return SimpleNamespace(x=pt.x(), y=pt.y())

        viewer = SimpleNamespace(
            current_pdf=doc,
            current_page_idx=0,
            mode="region_ocr",
            page_rect=fitz.Rect(0, 0, 612, 792),
            pixmap_width=612,
            pixmap_height=792,
            scene_to_pdf=scene_to_pdf,
            page_annotations={},
            _clean_redacted_doc=None,
            pageSelectionChanged=SimpleNamespace(connect=lambda f: None),
            viewport=lambda: vp,
        )
        controller = DirectViewerRegionOCRController(main_window, viewer)
        return doc, main_window, vp, controller

    def _close(self, doc, main_window, vp, controller):
        controller.reset()
        self._app.processEvents()
        # イベントフィルタを外してから破棄する。外さずに controller
        # だけ先に消すと、終了時に vp のイベントが消えたフィルタへ
        # 届いて RuntimeError で落ちる。
        vp.removeEventFilter(controller)
        controller.deleteLater()
        self._app.processEvents()
        main_window.close()
        vp.close()
        self._app.processEvents()
        doc.close()

    def _missing_model_patches(self):
        from unittest import mock

        import core.ocr_engine as ocr_engine

        info = {
            "files": ["det.onnx", "rec.onnx"],
            "total_mb": 151,
            "url": "https://lab.ndl.go.jp/dataset/ndlocr-lite/onnx/v2/",
        }
        return (
            mock.patch.object(ocr_engine, "engine_ready", return_value=False),
            mock.patch.object(ocr_engine, "missing_model_info", return_value=info),
        )

    def test_declined_does_not_start_ocr(self):
        from unittest import mock

        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QMessageBox

        import ui.region_ocr_ext as region_mod

        doc, main_window, vp, controller = self._make_controller()
        try:
            ready, missing = self._missing_model_patches()
            with mock.patch.object(sys, "platform", "win32"):
                with ready, missing:
                    with mock.patch.object(
                            QMessageBox, "question",
                            return_value=QMessageBox.StandardButton.No):
                        with mock.patch.object(
                                region_mod, "run_ocr_on_qimage",
                                return_value=[]) as run_mock:
                            controller.start_async_ocr_on_scene_rect(
                                QRectF(10, 10, 60, 60))
                            QTest.qWait(300)
                            self._app.processEvents()
                            run_mock.assert_not_called()
            self.assertIsNone(controller._active_worker)
        finally:
            self._close(doc, main_window, vp, controller)

    def test_accepted_starts_ocr(self):
        from unittest import mock

        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QMessageBox

        import ui.region_ocr_ext as region_mod

        doc, main_window, vp, controller = self._make_controller()
        try:
            ready, missing = self._missing_model_patches()
            with mock.patch.object(sys, "platform", "win32"):
                with ready, missing:
                    with mock.patch.object(
                            QMessageBox, "question",
                            return_value=QMessageBox.StandardButton.Yes):
                        with mock.patch.object(
                                region_mod, "run_ocr_on_qimage",
                                return_value=[]) as run_mock:
                            controller.start_async_ocr_on_scene_rect(
                                QRectF(10, 10, 60, 60))
                            for _ in range(50):
                                if run_mock.called:
                                    break
                                QTest.qWait(100)
                                self._app.processEvents()
                            self.assertTrue(run_mock.called)
        finally:
            self._close(doc, main_window, vp, controller)


if __name__ == "__main__":
    unittest.main()
