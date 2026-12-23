# -*- coding: utf-8 -*-
"""NDLOCR-Lite エンジン（core/ndl_ocr.py）のテスト。

実際のパイプライン（ONNXモデル）は使わず、行結果の変換と
バッチ処理の枠組みだけを検証する。実エンジンでの読み取り確認は
合成文書による手動検証で行う。
"""
import sys
import threading
import types
import unittest
from importlib.util import find_spec
from pathlib import Path

from PyQt6.QtWidgets import QApplication

from core import ndl_ocr


def _line(text, x, y, w, h, vertical=False):
    return {
        "boundingBox": [[x, y], [x, y + h], [x + w, y], [x + w, y + h]],
        "text": text,
        "isVertical": "true" if vertical else "false",
        "confidence": 0.9,
    }


def _line_raw_vertical(text, x, y, w, h, raw_vertical):
    line = _line(text, x, y, w, h)
    line["isVertical"] = raw_vertical
    return line


class TestLinesToChunks(unittest.TestCase):
    def test_single_line_becomes_one_chunk(self):
        chunks = ndl_ocr._lines_to_chunks(
            [_line("*38,233", 100, 50, 120, 30)], fix_numeric=True, numeric_only=False
        )
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["text"], "*38,233")
        self.assertEqual(chunks[0]["bbox"], (100.0, 50.0, 220.0, 80.0))

    def test_far_apart_cells_stay_separate(self):
        lines = [
            _line("09-28", 40, 50, 80, 30),
            _line("*13,971", 300, 50, 110, 30),
            _line("*4,194,516", 700, 50, 160, 30),
        ]
        chunks = ndl_ocr._lines_to_chunks(lines, fix_numeric=True, numeric_only=False)
        texts = [c["text"] for c in chunks]
        self.assertEqual(texts, ["09-28", "*13,971", "*4,194,516"])

    def test_empty_lines_are_skipped(self):
        lines = [_line("  ", 0, 0, 10, 10), _line("オリコ", 0, 40, 60, 30)]
        chunks = ndl_ocr._lines_to_chunks(lines, fix_numeric=True, numeric_only=False)
        self.assertEqual([c["text"] for c in chunks], ["オリコ"])

    def test_vertical_line_is_standalone_chunk(self):
        lines = [
            _line("合計", 300, 40, 30, 90, vertical=True),
            _line("12,300円", 40, 50, 120, 30),
        ]
        chunks = ndl_ocr._lines_to_chunks(lines, fix_numeric=True, numeric_only=False)
        texts = sorted(c["text"] for c in chunks)
        self.assertEqual(texts, ["12,300円", "合計"])
        vertical = [c for c in chunks if c["text"] == "合計"][0]
        self.assertEqual(vertical["bbox"], (300.0, 40.0, 330.0, 130.0))
        self.assertTrue(vertical.get("vertical"))
        horizontal = [c for c in chunks if c["text"] == "12,300円"][0]
        self.assertFalse(horizontal.get("vertical"))

    def test_vertical_flag_accepts_bool_true(self):
        lines = [_line_raw_vertical("縦書き", 10, 10, 30, 120, True)]
        chunks = ndl_ocr._lines_to_chunks(lines, fix_numeric=True, numeric_only=False)
        self.assertEqual(len(chunks), 1)
        self.assertTrue(chunks[0].get("vertical"))

    def test_narrow_gap_cells_merge_like_word_engine(self):
        # 既存の単語結合と同じ挙動（間隔が狭い隣セルは1つの chunk になる）を記録する
        lines = [
            _line("あいう", 40, 50, 90, 30),
            _line("えお", 140, 50, 60, 30),
        ]
        chunks = ndl_ocr._lines_to_chunks(lines, fix_numeric=True, numeric_only=False)
        self.assertEqual([c["text"] for c in chunks], ["あいうえお"])


@unittest.skipUnless(
    find_spec("numpy") and find_spec("PIL"), "numpy/Pillow がない環境ではスキップ"
)
class TestBatchWithFakePipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        from PyQt6.QtGui import QImage

        self.qimg = QImage(200, 100, QImage.Format.Format_RGB32)
        self.qimg.fill(0xFFFFFFFF)

        fake_ocr = types.ModuleType("ocr")

        def fake_run(detector, r30, r50, r100, inputname, img, outputpath, save_viz=False):
            return {
                "json_lines": [
                    _line("テスト", 10, 10, 80, 25),
                    _line("*1,017,520", 10, 50, 140, 25),
                ]
            }

        fake_ocr._run_ocr_on_image_array = fake_run
        self._orig_ocr_mod = sys.modules.get("ocr")
        sys.modules["ocr"] = fake_ocr
        self._orig_ensure = ndl_ocr._ensure_engine
        ndl_ocr._ensure_engine = lambda *a, **k: (
            object(), object(), object(), object())

    def tearDown(self):
        ndl_ocr._ensure_engine = self._orig_ensure
        if self._orig_ocr_mod is None:
            sys.modules.pop("ocr", None)
        else:
            sys.modules["ocr"] = self._orig_ocr_mod

    def test_batch_returns_chunks_per_page_and_reports_progress(self):
        done = []
        results = ndl_ocr.run_ndl_ocr_batch_on_qimages(
            [self.qimg, self.qimg], progress_callback=done.append
        )
        self.assertEqual(len(results), 2)
        for page_chunks in results:
            texts = [c["text"] for c in page_chunks]
            self.assertIn("テスト", texts)
            self.assertIn("*1,017,520", texts)
        self.assertEqual(done, [0, 1])

    def test_batch_cancelled_returns_empty(self):
        cancel = threading.Event()
        cancel.set()
        self.assertEqual(
            ndl_ocr.run_ndl_ocr_batch_on_qimages([self.qimg], cancel_event=cancel),
            [],
        )

    def test_single_image_wrapper(self):
        chunks = ndl_ocr.run_ndl_ocr_on_qimage(self.qimg)
        self.assertTrue(any(c["text"] == "テスト" for c in chunks))

    def test_null_image_returns_empty(self):
        from PyQt6.QtGui import QImage

        self.assertEqual(ndl_ocr.run_ndl_ocr_on_qimage(QImage()), [])


class TestMissingModelInfo(unittest.TestCase):
    """不足モデルの検出（確認ダイアログの表示用）が、ダウンロード
    なしで正しく分かること（監査 B-2）。"""

    def setUp(self):
        import hashlib
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._det_hash = hashlib.sha256(b"det-content").hexdigest()
        self._rec_hash = hashlib.sha256(b"rec-content").hexdigest()

        fake_ocr = types.ModuleType("ocr")
        fake_ocr.__file__ = str(tmp / "ocr.py")
        self._orig_ocr = sys.modules.get("ocr")
        sys.modules["ocr"] = fake_ocr

        fake_dl = types.ModuleType("model_download")
        fake_dl.MODELS = {
            "det_weights": ("det.onnx", self._det_hash),
            "rec_weights": ("rec.onnx", self._rec_hash),
        }
        fake_dl.model_cache_dir = lambda: tmp / "cache"
        self._orig_dl = sys.modules.get("model_download")
        sys.modules["model_download"] = fake_dl
        self._tmp_path = tmp

    def tearDown(self):
        if self._orig_ocr is None:
            sys.modules.pop("ocr", None)
        else:
            sys.modules["ocr"] = self._orig_ocr
        if self._orig_dl is None:
            sys.modules.pop("model_download", None)
        else:
            sys.modules["model_download"] = self._orig_dl
        self._tmp.cleanup()

    def test_all_missing(self):
        info = ndl_ocr.missing_model_info()
        self.assertIsNotNone(info)
        self.assertEqual(info["files"], ["det.onnx", "rec.onnx"])
        self.assertEqual(info["total_mb"], 39 + 41)
        self.assertEqual(
            info["url"], "https://lab.ndl.go.jp/dataset/ndlocr-lite/onnx/v2/")

    def test_cached_with_correct_hash_is_not_missing(self):
        cache = self._tmp_path / "cache"
        cache.mkdir()
        (cache / "det.onnx").write_bytes(b"det-content")
        info = ndl_ocr.missing_model_info()
        self.assertEqual(info["files"], ["rec.onnx"])
        self.assertEqual(info["total_mb"], 41)

    def test_cached_with_wrong_hash_is_missing(self):
        cache = self._tmp_path / "cache"
        cache.mkdir()
        (cache / "det.onnx").write_bytes(b"broken-content")
        info = ndl_ocr.missing_model_info()
        self.assertIn("det.onnx", info["files"])

    def test_bundled_model_is_not_missing(self):
        model_dir = self._tmp_path / "model"
        model_dir.mkdir()
        (model_dir / "det.onnx").write_bytes(b"anything")
        cache = self._tmp_path / "cache"
        cache.mkdir()
        (cache / "rec.onnx").write_bytes(b"rec-content")
        self.assertIsNone(ndl_ocr.missing_model_info())

    def test_no_ndlocr_lite_returns_none(self):
        # sys.modules から pop するだけでは、NDLOCR-Lite が入っている
        # 環境では import が本物の model_download を読み直してしまい、
        # モデル不足の dict が返って FAIL する。None を入れておくと
        # import が ImportError になり、環境によらず「読めない」状態を
        # 再現できる（missing_model_info は except Exception で None
        # を返す）。tearDown で元の fake に戻す。
        sys.modules["model_download"] = None
        self.assertIsNone(ndl_ocr.missing_model_info())

    def test_base_dir_failure_raises(self):
        """監査 R2 B-2：model_download は読めたのに基準フォルダが
        分からない場合は、None（不足なし）ではなく例外にする。

        ライブラリがある以上はダウンロードが起きうるため、不足の
        有無が分からないまま進ませない（fail-closed）。呼び出し側の
        _ensure_engine は ModelDownloadConfirmationRequired(None)
        にし、confirm_model_download は False を返す。
        """
        from unittest import mock

        with mock.patch.object(
                ndl_ocr, "_ndl_base_dir",
                side_effect=RuntimeError("base dir boom")):
            with self.assertRaises(RuntimeError):
                ndl_ocr.missing_model_info()


class TestEngineLoadCancel(unittest.TestCase):
    """エンジン準備（モデル取得・読み込み）中の中止ができること（監査 B-2）。

    修正前は _ensure_engine が cancel_event を取らず、ダウンロード
    ループ中に中止ができなかった。
    """

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        from PyQt6.QtGui import QImage

        self.qimg = QImage(200, 100, QImage.Format.Format_RGB32)
        self.qimg.fill(0xFFFFFFFF)
        self._orig_sync = ndl_ocr._load_engine_sync
        self._orig_engine = ndl_ocr._ENGINE
        self._orig_thread = ndl_ocr._load_thread
        self._orig_error = ndl_ocr._load_error
        self._release = threading.Event()

        def slow_load(cancel_event=None):
            # ダウンロード中のふりをして待つ（テスト側が解放するまで）
            self._release.wait(timeout=30)
            return (object(), object(), object(), object())

        ndl_ocr._load_engine_sync = slow_load
        ndl_ocr._ENGINE = None
        ndl_ocr._load_thread = None
        ndl_ocr._load_error = None
        # _ensure_engine は読み込みスレッドを立てる前に
        # missing_model_info() を見る。NDLOCR-Lite が入っている環境では
        # モデルが未取得のため dict が返り、承認なしでは
        # ModelDownloadConfirmationRequired になって読み込みスレッドが
        # 立たない。モデルが揃っているふりをして、読み込みが遅い状態を
        # 環境によらず再現する。
        self._orig_missing = ndl_ocr.missing_model_info
        ndl_ocr.missing_model_info = lambda: None

    def tearDown(self):
        self._release.set()
        thread = ndl_ocr._load_thread
        if thread is not None:
            thread.join(timeout=5)
        ndl_ocr.missing_model_info = self._orig_missing
        ndl_ocr._load_engine_sync = self._orig_sync
        ndl_ocr._ENGINE = self._orig_engine
        ndl_ocr._load_thread = self._orig_thread
        ndl_ocr._load_error = self._orig_error

    def test_cancel_during_engine_load_returns_quickly(self):
        import time

        cancel = threading.Event()
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        start = time.monotonic()
        try:
            result = ndl_ocr.run_ndl_ocr_batch_on_qimages(
                [self.qimg], cancel_event=cancel)
        finally:
            timer.cancel()
        self.assertEqual(result, [])
        # 読み込みが終わるのを待たずに中止できていること
        self.assertLess(time.monotonic() - start, 2.0)
        # 読み込み自体は裏で続いている（ダウンロードを中断しない設計）
        self.assertTrue(ndl_ocr._load_thread.is_alive())


class TestApplyInsertedCount(unittest.TestCase):
    """適用処理が「埋め込めたブロック数」を返すことの検証。

    認識したのに埋め込みが0件だったケースを、ダイアログ側で
    検出して警告するために使う戻り値。
    """

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def test_returns_inserted_count_and_text_is_searchable(self):
        import fitz

        from core.ocr_cleaner import apply_cleaned_image_and_ocr_to_page

        doc = fitz.open()
        doc.new_page(width=400, height=300)
        chunks = [
            {"text": "領収書", "bbox": (20.0, 30.0, 120.0, 60.0)},
            {"text": "合計3,140円", "bbox": (20.0, 100.0, 200.0, 130.0)},
            {"text": "縦書き", "bbox": (300.0, 30.0, 330.0, 150.0),
             "vertical": True},
        ]
        inserted = apply_cleaned_image_and_ocr_to_page(
            doc=doc, page_idx=0, cleaned_qimg=None, ocr_chunks=chunks,
            ocr_img_size=(400, 300), apply_cleaned_visual=False,
        )
        self.assertEqual(inserted, 3)
        extracted = doc[0].get_text("text")
        # フォントによっては抽出時に互換文字へ寄る字があるため、
        # 埋め込みの有無は合計の文字列と検索ヒットで確認する
        self.assertIn("合計3,140円", extracted)
        self.assertGreaterEqual(len(doc[0].search_for("合計3,140円")), 1)
        doc.close()

    def test_no_chunks_returns_zero(self):
        import fitz

        from core.ocr_cleaner import apply_cleaned_image_and_ocr_to_page

        doc = fitz.open()
        doc.new_page(width=200, height=200)
        inserted = apply_cleaned_image_and_ocr_to_page(
            doc=doc, page_idx=0, cleaned_qimg=None, ocr_chunks=[],
            ocr_img_size=(200, 200), apply_cleaned_visual=False,
        )
        self.assertEqual(inserted, 0)
        doc.close()


class TestModelDownloadConfirm(unittest.TestCase):
    """OCRモデル不足時のダウンロード前確認（監査 B-2）。

    修正前は確認がなく、約151MBのダウンロードが無言で始まっていた。
    """

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _make_dialog(self):
        import fitz
        from types import SimpleNamespace

        from ui.ocr_dialog import ScanCleanOcrDialog

        doc = fitz.open()
        doc.new_page(width=200, height=200)
        viewer = SimpleNamespace(current_pdf=doc, current_page_idx=0)
        dlg = ScanCleanOcrDialog(viewer)
        return doc, dlg

    def test_declined_when_user_says_no(self):
        from unittest import mock

        from PyQt6.QtWidgets import QMessageBox

        import core.ocr_engine as ocr_engine

        doc, dlg = self._make_dialog()
        try:
            info = {
                "files": ["det.onnx", "rec.onnx"],
                "total_mb": 80,
                "url": "https://lab.ndl.go.jp/dataset/ndlocr-lite/onnx/v2/",
            }
            with mock.patch.object(
                    ocr_engine, "engine_ready", return_value=False):
                with mock.patch.object(
                        ocr_engine, "missing_model_info",
                        return_value=info):
                    with mock.patch.object(
                            QMessageBox, "question",
                            return_value=QMessageBox.StandardButton.No
                            ) as q:
                        self.assertFalse(dlg._confirm_model_download())
                        text = q.call_args.args[2]
                        self.assertIn("lab.ndl.go.jp", text)
                        self.assertIn("約80MB", text)
                        self.assertIn("det.onnx", text)
        finally:
            dlg.close()
            doc.close()

    def test_accepted_when_user_says_yes(self):
        from unittest import mock

        from PyQt6.QtWidgets import QMessageBox

        import core.ocr_engine as ocr_engine

        doc, dlg = self._make_dialog()
        try:
            info = {"files": ["det.onnx"], "total_mb": 39,
                    "url": "https://lab.ndl.go.jp/dataset/ndlocr-lite/onnx/v2/"}
            with mock.patch.object(
                    ocr_engine, "engine_ready", return_value=False):
                with mock.patch.object(
                        ocr_engine, "missing_model_info",
                        return_value=info):
                    with mock.patch.object(
                            QMessageBox, "question",
                            return_value=QMessageBox.StandardButton.Yes):
                        self.assertTrue(dlg._confirm_model_download())
        finally:
            dlg.close()
            doc.close()

    def test_no_confirm_when_engine_ready(self):
        from unittest import mock

        import core.ocr_engine as ocr_engine

        doc, dlg = self._make_dialog()
        try:
            with mock.patch.object(
                    ocr_engine, "engine_ready", return_value=True):
                with mock.patch.object(
                        ocr_engine, "missing_model_info",
                        side_effect=AssertionError("呼ばれてはいけない")):
                    self.assertTrue(dlg._confirm_model_download())
        finally:
            dlg.close()
            doc.close()


class TestTestOcrButtonConfirm(unittest.TestCase):
    """「このページでOCRをテスト実行」ボタンのモデル不足時確認。

    監査 B-2 の迂回路：修正前は _confirm_model_download() を呼ばず、
    モデル欠落時に確認なしで約151MBのダウンロードが始まっていた。
    """

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _make_dialog_with_image(self):
        import fitz
        from types import SimpleNamespace

        from PyQt6.QtGui import QImage

        from ui.ocr_dialog import ScanCleanOcrDialog

        doc = fitz.open()
        doc.new_page(width=200, height=200)
        viewer = SimpleNamespace(current_pdf=doc, current_page_idx=0)
        dlg = ScanCleanOcrDialog(viewer)
        img = QImage(100, 100, QImage.Format.Format_RGB32)
        img.fill(0xFFFFFF)
        dlg._cleaned_qimg = img
        return doc, dlg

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

        import ui.ocr_dialog as dlg_mod

        doc, dlg = self._make_dialog_with_image()
        try:
            ready, missing = self._missing_model_patches()
            with ready, missing:
                with mock.patch.object(
                        QMessageBox, "question",
                        return_value=QMessageBox.StandardButton.No):
                    with mock.patch.object(
                            dlg_mod, "run_ocr_on_qimage",
                            return_value=[]) as run_mock:
                        dlg._on_test_ocr_clicked()
                        QTest.qWait(300)
                        self._app.processEvents()
                        run_mock.assert_not_called()
            self.assertIsNone(dlg._test_cancel_event)
        finally:
            dlg.close()
            doc.close()

    def test_accepted_starts_ocr(self):
        from unittest import mock

        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QMessageBox

        import ui.ocr_dialog as dlg_mod

        doc, dlg = self._make_dialog_with_image()
        try:
            ready, missing = self._missing_model_patches()
            with ready, missing:
                with mock.patch.object(
                        QMessageBox, "question",
                        return_value=QMessageBox.StandardButton.Yes):
                    with mock.patch.object(
                            dlg_mod, "run_ocr_on_qimage",
                            return_value=[]) as run_mock:
                        dlg._on_test_ocr_clicked()
                        for _ in range(50):
                            if run_mock.called:
                                break
                            QTest.qWait(100)
                            self._app.processEvents()
                        self.assertTrue(run_mock.called)
        finally:
            dlg.close()
            doc.close()


class TestDialogDefaultMode(unittest.TestCase):
    """ダイアログの標準の実行内容が「OCR文字も埋め込む」であること。

    以前は「色抜き画像のみ」が標準で、テスト実行で文字が見えても
    そのまま適用すると埋め込まれない、という落とし穴があった。
    """

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def test_default_action_mode_includes_ocr(self):
        import fitz
        from types import SimpleNamespace

        from ui.ocr_dialog import ScanCleanOcrDialog

        doc = fitz.open()
        doc.new_page(width=200, height=200)
        viewer = SimpleNamespace(current_pdf=doc, current_page_idx=0)
        dlg = ScanCleanOcrDialog(viewer)
        try:
            self.assertEqual(dlg.combo_action_mode.currentData(), "both")
            clean_item = dlg.combo_action_mode.findData("clean_only")
            self.assertGreaterEqual(clean_item, 0)
            self.assertIn(
                "埋め込まない",
                dlg.combo_action_mode.itemText(clean_item),
            )
        finally:
            dlg.close()
            doc.close()


@unittest.skipUnless(find_spec("numpy"), "numpy がない環境ではスキップ")
class TestQImageToArray(unittest.TestCase):
    def test_shape_and_pixel_values(self):
        from PyQt6.QtGui import QColor, QImage

        img = QImage(4, 2, QImage.Format.Format_RGB32)
        img.fill(QColor(10, 20, 30))
        img.setPixelColor(3, 1, QColor(200, 100, 50))
        arr = ndl_ocr._qimage_to_rgb_array(img)
        self.assertEqual(arr.shape, (2, 4, 3))
        self.assertEqual(list(arr[0, 0]), [10, 20, 30])
        self.assertEqual(list(arr[1, 3]), [200, 100, 50])


if __name__ == "__main__":
    unittest.main()


class TestOffsetMediaboxApply:
    """原点がずれた MediaBox のページでも適用が例外なく終わり、
    回転が元に戻ること（監査で見つけた実バグの回帰防止）。"""

    def test_offset_mediabox_rotated_page(self):
        import fitz
        from core.ocr_cleaner import apply_cleaned_image_and_ocr_to_page

        doc = fitz.open()
        page = doc.new_page(width=400, height=300)
        page.set_mediabox(fitz.Rect(100, 80, 500, 380))
        try:
            page.set_cropbox(fitz.Rect(120, 90, 480, 290))
        except Exception:
            pass
        page.set_rotation(90)
        vw, vh = int(page.rect.width), int(page.rect.height)
        chunk = {"text": "オフセット", "bbox": (30.0, 40.0, 180.0, 70.0)}
        inserted = apply_cleaned_image_and_ocr_to_page(
            doc=doc, page_idx=0, cleaned_qimg=None, ocr_chunks=[chunk],
            ocr_img_size=(vw, vh), apply_cleaned_visual=False)
        assert inserted == 1
        assert doc[0].rotation == 90
        # cropbox も元どおりに戻っていること
        assert fitz.Rect(doc[0].cropbox) == fitz.Rect(120, 90, 480, 290)
        # 文字が入っていること（原点ずれMediaBoxではMuPDFの抽出が
        # 一部を取りこぼすことがあるため、入った文字の一部で確認）
        assert "セット" in doc[0].get_text()
        doc.close()

