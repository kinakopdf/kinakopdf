# -*- coding: utf-8 -*-
"""監査 U1a＋U1b（スキャン系）修正の回帰テスト（2026-12-22）。

- deskew._ink_points の巨大 pixmap（A-1）
- page_render_dpi の 36dpi 下限による上限無効化（A-2）
- load_photo_image のサイズ上限なし（A-3）
- receipt_split.analyze_document の全ページ QImage 保持（A-4）
- geometry.normalize_page_rotation の except: pass（A-5）
- 写真→PDF保存で開いているPDF自身への上書き（A-6）

メモリ量そのものは環境依存のため、画素数・保持の有無など
決定的な条件で assert する。
"""
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_THIS_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _THIS_DIR.parent if (_THIS_DIR.name == "tests" or not (_THIS_DIR / "core").is_dir()) else _THIS_DIR
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz


def _ensure_app():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _make_tilted_lines_page(width_pt, height_pt, angle_deg=3.0):
    """angle_deg だけ傾いた横線を並べたページ（画像検出用）。"""
    doc = fitz.open()
    page = doc.new_page(width=width_pt, height=height_pt)
    ang = math.radians(angle_deg)
    step = 60
    y0 = 50
    while y0 < height_pt - 20:
        page.draw_line(
            fitz.Point(1.0, y0),
            fitz.Point(width_pt - 1.0, y0 + (width_pt - 2.0) * math.tan(ang)),
            color=(0, 0, 0), width=0.5)
        y0 += step
    return doc


def _make_rotated_crop_doc():
    """回転＋CropBox窓のあるページ（平行移動ステップが走る条件）。

    tests/test_deskew.py と同じ作り方。CropBox (100,200)-(400,500)、
    Rotate 270。ずれ量 s = (200+500)-(0+842.4) = -142.4 ≠ 0 のため、
    normalize_page_rotation は最後に内容を平行移動する。
    """
    doc = fitz.open()
    page = doc.new_page(width=595.68, height=842.4)
    cb = fitz.Rect(100.0, 200.0, 400.0, 500.0)
    page.draw_rect(cb, color=(0, 0, 0), width=3.0)
    doc.xref_set_key(page.xref, "CropBox", "[100.0 342.4 400.0 642.4]")
    doc.xref_set_key(page.xref, "Rotate", "270")
    tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
    tmp.close()
    doc.save(tmp.name)
    doc.close()
    return fitz.open(tmp.name)


def _save_png(path, width, height):
    """白ベタの PNG を作る（ファイルは小さいが展開は大きい）。"""
    from PyQt6.QtGui import QColor, QImage

    _ensure_app()
    img = QImage(width, height, QImage.Format.Format_RGB32)
    img.fill(QColor(255, 255, 255))
    assert img.save(str(path), "PNG")
    return img


class TestDeskewInkPointsCap(unittest.TestCase):
    """A-1: _ink_points の pixmap が MAX_RENDER_PIXELS を超えない。"""

    def _spy_pixmap(self, page, func):
        orig = fitz.Page.get_pixmap
        seen = {}

        def spy(self, *args, **kwargs):
            pix = orig(self, *args, **kwargs)
            seen["w"] = pix.width
            seen["h"] = pix.height
            return pix

        with mock.patch.object(fitz.Page, "get_pixmap", spy):
            return func(page), seen

    def test_tall_page_pixmap_within_limit(self):
        from core.deskew import _ink_points
        from core.geometry import MAX_RENDER_PIXELS

        doc = _make_tilted_lines_page(10.0, 3600.0)
        try:
            _pts, seen = self._spy_pixmap(doc[0], _ink_points)
        finally:
            doc.close()
        # 修正前は 640×230400＝147.5MB
        self.assertLessEqual(seen["w"] * seen["h"], MAX_RENDER_PIXELS)

    def test_tall_page_skew_still_detected(self):
        from core.deskew import detect_skew_from_image

        doc = _make_tilted_lines_page(10.0, 3600.0)
        try:
            angle = detect_skew_from_image(doc[0])
        finally:
            doc.close()
        self.assertIsNotNone(angle)
        self.assertAlmostEqual(angle, 3.0, delta=1.0)

    def test_normal_page_unchanged(self):
        from core.deskew import _ink_points, detect_skew_from_image

        doc = _make_tilted_lines_page(595.0, 842.0)
        try:
            _pts, seen = self._spy_pixmap(doc[0], _ink_points)
            angle = detect_skew_from_image(doc[0])
        finally:
            doc.close()
        # A4 相当では従来どおり横幅 640px で描く
        self.assertEqual(seen["w"], 640)
        self.assertIsNotNone(angle)
        self.assertAlmostEqual(angle, 3.0, delta=1.0)

    def test_extreme_ratio_1_to_100_pixmap_within_limit(self):
        # 監査 R2 A-1：修正前は 490×48982＝24,001,180画素で上限超過
        from core.deskew import _ink_points
        from core.geometry import MAX_RENDER_PIXELS

        doc = _make_tilted_lines_page(10.0, 1000.0)
        try:
            _pts, seen = self._spy_pixmap(doc[0], _ink_points)
        finally:
            doc.close()
        self.assertLessEqual(seen["w"] * seen["h"], MAX_RENDER_PIXELS)

    def test_extreme_ratio_1_to_1000_pixmap_within_limit(self):
        # 監査 R2 A-1：修正前は 155×154859＝24,003,145画素で上限超過
        from core.deskew import _ink_points
        from core.geometry import MAX_RENDER_PIXELS

        doc = _make_tilted_lines_page(10.0, 10000.0)
        try:
            _pts, seen = self._spy_pixmap(doc[0], _ink_points)
        finally:
            doc.close()
        self.assertLessEqual(seen["w"] * seen["h"], MAX_RENDER_PIXELS)

    def test_extreme_ratio_1_to_100000_pixmap_within_limit(self):
        # 監査 R2 A-1：修正前は 16×1512150＝24,194,400画素で上限超過
        from core.deskew import _ink_points
        from core.geometry import MAX_RENDER_PIXELS

        doc = _make_tilted_lines_page(10.0, 1000000.0)
        try:
            _pts, seen = self._spy_pixmap(doc[0], _ink_points)
        finally:
            doc.close()
        self.assertLessEqual(seen["w"] * seen["h"], MAX_RENDER_PIXELS)

    def test_extreme_wide_page_pixmap_within_limit(self):
        # 横長方向（1000:1）の統合確認。fitz のページ寸法の上限
        # 14400pt までしか作れないため、数値側のテスト
        # （TestZoomWithinPixelLimit）と組み合わせて確認する。
        from core.deskew import _ink_points
        from core.geometry import MAX_RENDER_PIXELS

        doc = _make_tilted_lines_page(14400.0, 14.4)
        try:
            _pts, seen = self._spy_pixmap(doc[0], _ink_points)
        finally:
            doc.close()
        self.assertLessEqual(seen["w"] * seen["h"], MAX_RENDER_PIXELS)

    def test_extreme_ratio_1_to_1000_skew_still_detected(self):
        # 極端な縦横比でも傾き検出が働くこと（フォールバックで
        # 縮小しすぎて検出不能になっていないこと）
        from core.deskew import detect_skew_from_image

        doc = _make_tilted_lines_page(10.0, 10000.0)
        try:
            angle = detect_skew_from_image(doc[0])
        finally:
            doc.close()
        self.assertIsNotNone(angle)
        self.assertAlmostEqual(angle, 3.0, delta=1.0)


class TestZoomWithinPixelLimit(unittest.TestCase):
    """A-1 フォールバック：_zoom_within_pixel_limit が上限を保証する。

    fitz を使わない純粋な数値検証。縦横比と寸法を幅広く振っても、
    切り上げ後の画素数の積が MAX_RENDER_PIXELS 以下になること。
    """

    def test_guarantees_limit_across_ratios(self):
        from core.deskew import _zoom_within_pixel_limit
        from core.geometry import MAX_RENDER_PIXELS

        for w in (0.5, 1.0, 10.0, 100.0, 595.0, 10000.0):
            for h in (0.5, 1.0, 10.0, 100.0, 1000.0, 10000.0,
                      100000.0, 1000000.0, 10000000.0):
                zoom = _zoom_within_pixel_limit(w, h)
                self.assertGreater(zoom, 0.0)
                pixels = (math.ceil(w * zoom) * math.ceil(h * zoom))
                self.assertLessEqual(pixels, MAX_RENDER_PIXELS)

    def test_quick_counterexample_extreme_wide(self):
        # 監査 R2 再送 A-1：修正前は 154,919,333×1＝約1.55億画素で
        # 上限の 6.45 倍。幅が極端に大きく高さが極端に小さいページ。
        from core.deskew import _zoom_within_pixel_limit
        from core.geometry import MAX_RENDER_PIXELS

        zoom = _zoom_within_pixel_limit(1e8, 0.1)
        self.assertGreater(zoom, 0.0)
        pixels = (math.ceil(1e8 * zoom) * math.ceil(0.1 * zoom))
        self.assertLessEqual(pixels, MAX_RENDER_PIXELS)
        # 上限いっぱいまで使う（24,000,000×1）
        self.assertEqual(pixels, MAX_RENDER_PIXELS)

    def test_quick_counterexample_extreme_tall(self):
        # 反例の鏡像（縦長方向）。こちらは修正前も通っていたが、
        # 双方向の対称性を保証するため残す。
        from core.deskew import _zoom_within_pixel_limit
        from core.geometry import MAX_RENDER_PIXELS

        zoom = _zoom_within_pixel_limit(0.1, 1e8)
        self.assertGreater(zoom, 0.0)
        pixels = (math.ceil(0.1 * zoom) * math.ceil(1e8 * zoom))
        self.assertLessEqual(pixels, MAX_RENDER_PIXELS)
        self.assertEqual(pixels, MAX_RENDER_PIXELS)

    def test_guarantees_limit_independent_sweep(self):
        # 既存の test_guarantees_limit_across_ratios は w が最大
        # 10000.0・h が最大 1e7 までで、両方を独立に総当たりして
        # いなかったため、極端な横長の破綻領域を踏んでいない。
        # w・h をそれぞれ 0.1〜1e8 まで独立に振り、縦長・横長の
        # 両方向で上限を保証することを確認する。
        from core.deskew import _zoom_within_pixel_limit
        from core.geometry import MAX_RENDER_PIXELS

        widths = (0.1, 0.5, 1.0, 10.0, 100.0, 595.0, 1000.0,
                  10000.0, 100000.0, 1000000.0, 100000000.0)
        heights = (0.1, 0.5, 1.0, 10.0, 100.0, 1000.0, 10000.0,
                   100000.0, 1000000.0, 10000000.0, 100000000.0)
        for w in widths:
            for h in heights:
                zoom = _zoom_within_pixel_limit(w, h)
                self.assertGreater(zoom, 0.0)
                pixels = (math.ceil(w * zoom) * math.ceil(h * zoom))
                self.assertLessEqual(
                    pixels, MAX_RENDER_PIXELS, f"w={w} h={h}")

    def test_extreme_ratios_both_directions(self):
        # 縦横比 1:1e6〜1:1e10 を両方向に振る。
        from core.deskew import _zoom_within_pixel_limit
        from core.geometry import MAX_RENDER_PIXELS

        for ratio in (1e6, 1e8, 1e10):
            for w, h in ((ratio, 1.0), (1.0, ratio)):
                zoom = _zoom_within_pixel_limit(w, h)
                self.assertGreater(zoom, 0.0)
                pixels = (math.ceil(w * zoom) * math.ceil(h * zoom))
                self.assertLessEqual(pixels, MAX_RENDER_PIXELS)

    def test_a4_zoom_unchanged(self):
        # 通常ページ（A4：640×906）の挙動は不変であること。
        from core.deskew import _zoom_within_pixel_limit
        from core.geometry import MAX_RENDER_PIXELS

        zoom = _zoom_within_pixel_limit(640, 906)
        # 旧式の倍率 4117/640＝6.4328125 と 1e-7 以内で一致
        self.assertAlmostEqual(zoom, 6.4328125, delta=1e-7)
        # 切り上げ後の画素数も旧式と同じ 4117×5829
        self.assertEqual(math.ceil(640 * zoom), 4117)
        self.assertEqual(math.ceil(906 * zoom), 5829)
        self.assertLessEqual(4117 * 5829, MAX_RENDER_PIXELS)


class TestDpiWithinPixelLimit(unittest.TestCase):
    """A-2 再修正：_dpi_within_pixel_limit が上限を保証する。

    fitz を使わない純粋な数値検証。極端な横長では target_w が
    上限を超えて target_h が 1 に張り付き、修正前は 1e8×0.1pt で
    約1.55億画素（上限の6.45倍）になっていた。縦横比と寸法を
    幅広く振っても、切り上げ後の画素数の積が上限以下になること。
    """

    def test_guarantees_limit_across_ratios(self):
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        for w in (0.01, 0.1, 0.5, 1.0, 10.0, 100.0, 595.0, 10000.0,
                  1e6, 1e8, 1e10, 1e12):
            for h in (0.01, 0.1, 0.5, 1.0, 10.0, 100.0, 1000.0, 10000.0,
                      1e6, 1e8, 1e10, 1e12):
                dpi = _dpi_within_pixel_limit(w, h, MAX_RENDER_PIXELS)
                self.assertGreater(dpi, 0.0)
                pixels = (math.ceil(w * dpi / 72.0)
                          * math.ceil(h * dpi / 72.0))
                self.assertLessEqual(pixels, MAX_RENDER_PIXELS)

    def test_extreme_wide_page(self):
        # 監査 R2 A-2：修正前は 154919333×1＝約1.55億画素
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        dpi = _dpi_within_pixel_limit(1e8, 0.1, MAX_RENDER_PIXELS)
        pixels = (math.ceil(1e8 * dpi / 72.0)
                  * math.ceil(0.1 * dpi / 72.0))
        self.assertLessEqual(pixels, MAX_RENDER_PIXELS)

    def test_extreme_tall_page(self):
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        dpi = _dpi_within_pixel_limit(0.1, 1e8, MAX_RENDER_PIXELS)
        pixels = (math.ceil(0.1 * dpi / 72.0)
                  * math.ceil(1e8 * dpi / 72.0))
        self.assertLessEqual(pixels, MAX_RENDER_PIXELS)


class TestPageRenderDpi(unittest.TestCase):
    """A-2: 36dpi 下限が長辺上限・総画素数上限を無効化しない。"""

    def test_huge_square_page_uses_long_side_cap(self):
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import PAGE_RENDER_MAX_DIM, page_render_dpi

        dpi = page_render_dpi(14400.0, 14400.0)
        # 修正前は 36.0 に強制され 7200×7200＝5180万画素
        self.assertAlmostEqual(dpi, 18.0)
        self.assertLess(dpi, 36.0)
        self.assertAlmostEqual(14400.0 * dpi / 72.0, PAGE_RENDER_MAX_DIM)
        pixels = (14400.0 * dpi / 72.0) ** 2
        self.assertLessEqual(pixels, MAX_RENDER_PIXELS)

    def test_pixel_cap_branch(self):
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import page_render_dpi

        # 長辺上限を緩めても、総画素数上限が効く
        dpi = page_render_dpi(4000.0, 4000.0, max_dim=100000)
        analytic = 72.0 * math.sqrt(MAX_RENDER_PIXELS / (4000.0 * 4000.0))
        # 整数画素への丸め分だけ解析値よりわずかに小さくてよい
        self.assertLessEqual(dpi, analytic)
        self.assertGreater(dpi, analytic * 0.999)
        # 切り上げ後の整数画素数で上限以下になること（修正前は
        # 実測 4899×4899＝24,000,201画素とわずかに超過していた）
        pixels = math.ceil(4000.0 * dpi / 72.0) ** 2
        self.assertLessEqual(pixels, MAX_RENDER_PIXELS)

    def test_a4_unchanged(self):
        from core.photo_to_pdf import page_render_dpi

        self.assertAlmostEqual(page_render_dpi(595.28, 841.89), 200.0)

    def test_extreme_ratio_via_page_render_dpi(self):
        # A-2 再修正：長辺キャップが効かない条件でも、総画素数上限
        # を守ること（フォールバック経路を page_render_dpi から踏む）。
        # 修正前は 1e8×0.1pt で約1.55億画素になっていた。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import page_render_dpi

        for w, h in ((1e8, 0.1), (0.1, 1e8)):
            dpi = page_render_dpi(w, h, max_dim=10 ** 9)
            pixels = (math.ceil(w * dpi / 72.0)
                      * math.ceil(h * dpi / 72.0))
            self.assertLessEqual(pixels, MAX_RENDER_PIXELS)

    def test_default_max_dim_unchanged(self):
        # 既定 max_dim=3600 での挙動が不変であること。4000×4000pt
        # では長辺キャップが先に効き、dpi は 3600*72/4000＝64.8。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import page_render_dpi

        dpi = page_render_dpi(4000.0, 4000.0)
        self.assertAlmostEqual(dpi, 64.8)
        pixels = math.ceil(4000.0 * dpi / 72.0) ** 2
        self.assertLessEqual(pixels, MAX_RENDER_PIXELS)


class TestLoadPhotoImageLimit(unittest.TestCase):
    """A-3: 大きすぎる画像は読み込まずに分かるエラーにする。"""

    @classmethod
    def setUpClass(cls):
        cls._app = _ensure_app()

    def test_huge_png_rejected(self):
        from core.photo_to_pdf import MAX_PHOTO_PIXELS, load_photo_image

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "huge.png")
            _save_png(path, 7000, 7000)  # 4900万画素、展開 196MB
            with self.assertRaises(ValueError) as cm:
                load_photo_image(path)
            self.assertIn("大きすぎます", str(cm.exception))
            self.assertIn(f"{MAX_PHOTO_PIXELS:,}", str(cm.exception))

    def test_normal_photo_loads(self):
        from core.photo_to_pdf import load_photo_image

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "photo.png")
            _save_png(path, 800, 600)
            image = load_photo_image(path)
            self.assertEqual((image.width(), image.height()), (800, 600))

    def test_dialog_total_cap(self):
        """複数枚の合計が上限を超えたら、超えた分を追加しない。"""
        from ui.photo_to_pdf_dialog import PhotoToPdfDialog

        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "a.png")
            p2 = os.path.join(tmp, "b.png")
            _save_png(p1, 800, 600)
            _save_png(p2, 800, 600)
            dlg = PhotoToPdfDialog()
            try:
                # 合計上限を 50万画素に絞る（800×600＝48万画素の写真は
                # 1枚だけ入り、2枚目は合計 96万画素で上限を超える）
                with mock.patch(
                        "ui.photo_to_pdf_dialog.MAX_PHOTO_TOTAL_PIXELS",
                        500_000), \
                        mock.patch(
                            "ui.photo_to_pdf_dialog.QFileDialog") as mock_fd, \
                        mock.patch(
                            "ui.photo_to_pdf_dialog.QMessageBox") as mock_mb:
                    mock_fd.getOpenFileNames.return_value = ([p1, p2], "")
                    dlg._add_images()
                self.assertEqual(len(dlg._items), 1)
                self.assertTrue(mock_mb.warning.called)
                warned = str(mock_mb.warning.call_args)
                self.assertIn("合計", warned)
            finally:
                dlg.close()


class TestReceiptSplitStreaming(unittest.TestCase):
    """A-4: analyze_document がフル解像度 QImage を保持しない。"""

    @classmethod
    def setUpClass(cls):
        cls._app = _ensure_app()

    def test_analyze_returns_preview_only(self):
        from test_receipt_split import make_sheet_image, sheet_pdf_bytes

        from core.receipt_split import PREVIEW_MAX_DIM, analyze_document

        doc = fitz.open(
            stream=sheet_pdf_bytes(make_sheet_image(True)), filetype="pdf")
        try:
            pages = analyze_document(doc)
        finally:
            doc.close()
        self.assertEqual(len(pages), 1)
        info = pages[0]
        # プレビューは長辺 880px 以下（フル解像度は 1654×2339）
        self.assertLessEqual(
            max(info["image"].width(), info["image"].height()),
            PREVIEW_MAX_DIM)
        self.assertIn("preview_scale", info)
        self.assertLess(info["preview_scale"], 1.0)
        self.assertTrue(info["quads"])

    def test_total_retained_pixels_bounded(self):
        """複数ページでも、保持するのはプレビュー分だけ。"""
        from test_receipt_split import make_sheet_image, sheet_pdf_bytes

        from core.receipt_split import PREVIEW_MAX_DIM, analyze_document

        doc = fitz.open()
        try:
            data = sheet_pdf_bytes(make_sheet_image(True))
            src = fitz.open(stream=data, filetype="pdf")
            try:
                for _ in range(5):
                    doc.insert_pdf(src)
            finally:
                src.close()
            pages = analyze_document(doc)
        finally:
            doc.close()
        self.assertEqual(len(pages), 5)
        total = sum(
            info["image"].width() * info["image"].height()
            for info in pages)
        # 1ページのプレビューは最大で 880×1241 画素。5ページ分でも
        # 修正前のフル解像度（15.5MB×5＝約77MB相当）より小さい
        self.assertLessEqual(total, 5 * PREVIEW_MAX_DIM * 1241)

    def test_render_full_page_image_matches_analyze(self):
        from test_receipt_split import make_sheet_image, sheet_pdf_bytes

        from core.receipt_split import render_full_page_image

        doc = fitz.open(
            stream=sheet_pdf_bytes(make_sheet_image(True)), filetype="pdf")
        try:
            image, dpi = render_full_page_image(doc, 0)
        finally:
            doc.close()
        # A4 を 200dpi で描いたフル解像度（従来の analyze と同じ）
        self.assertEqual((image.width(), image.height()), (1654, 2339))
        self.assertAlmostEqual(dpi, 200.0)

    def test_save_roundtrip_with_rescaled_quads(self):
        """プレビュー座標の四隅を倍率で戻し、フル解像度で保存できる。"""
        from test_receipt_split import make_sheet_image, sheet_pdf_bytes

        from core.receipt_split import (
            analyze_document,
            build_receipt_pdf_bytes,
            render_full_page_image,
        )

        doc = fitz.open(
            stream=sheet_pdf_bytes(make_sheet_image(True)), filetype="pdf")
        try:
            pages = analyze_document(doc)
            info = pages[0]
            self.assertTrue(info["quads"])
            scale = info["preview_scale"]
            full_image, full_dpi = render_full_page_image(doc, 0)
            full_quad = [(x / scale, y / scale)
                         for (x, y) in info["quads"][0]]
            data = build_receipt_pdf_bytes(
                full_image, full_quad, full_dpi)
        finally:
            doc.close()
        out = fitz.open(stream=data, filetype="pdf")
        try:
            self.assertEqual(len(out), 1)
            self.assertGreater(out[0].rect.width, 50)
            self.assertGreater(out[0].rect.height, 50)
        finally:
            out.close()

    def test_dialog_drops_preview_and_saves_from_full_res(self):
        """ダイアログはプレビュー画像を手放し、保存時に描き直す。"""
        from test_receipt_split import make_sheet_image, sheet_pdf_bytes

        from ui.receipt_split_dialog import ReceiptSplitDialog

        doc = fitz.open(
            stream=sheet_pdf_bytes(make_sheet_image(True)), filetype="pdf")
        try:
            dlg = ReceiptSplitDialog(None, doc, "テスト")
            try:
                self.assertTrue(dlg._pages)
                # 編集部品を作った時点でプレビュー画像は手放している
                self.assertIsNone(dlg._pages[0]["image"])
                self.assertIsNotNone(dlg._pages[0]["editor"])
                with tempfile.TemporaryDirectory() as tmp:
                    with mock.patch(
                            "ui.receipt_split_dialog.QFileDialog"
                    ) as mock_fd, mock.patch(
                            "ui.receipt_split_dialog.QMessageBox"):
                        mock_fd.getExistingDirectory.return_value = tmp
                        dlg._save_all()
                    saved = sorted(Path(tmp).glob("*.pdf"))
                    self.assertEqual(len(saved), 6)
                    out = fitz.open(saved[0])
                    try:
                        self.assertEqual(len(out), 1)
                    finally:
                        out.close()
            finally:
                dlg.close()
        finally:
            doc.close()


class TestNormalizePageRotationFailure(unittest.TestCase):
    """A-5: 平行移動ステップの失敗が RuntimeError で伝わる。"""

    def _failing_insert_contents(self, orig):
        """remove_rotation() の呼び出し（1回目）は通し、
        平行移動ステップ（2回目）だけ失敗させる。"""
        calls = {"n": 0}

        def wrapper(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("insert_contents boom")
            return orig(*args, **kwargs)

        return wrapper

    def test_translation_failure_raises(self):
        import pymupdf

        from core.geometry import normalize_page_rotation

        doc = _make_rotated_crop_doc()
        try:
            work = fitz.open()
            try:
                work.insert_pdf(doc, from_page=0, to_page=0)
                orig = pymupdf.TOOLS._insert_contents
                with mock.patch.object(
                        pymupdf.TOOLS, "_insert_contents",
                        self._failing_insert_contents(orig)):
                    with self.assertRaises(RuntimeError) as cm:
                        normalize_page_rotation(work[0])
                self.assertIn("平行移動", str(cm.exception))
                self.assertIsInstance(cm.exception.__cause__, RuntimeError)
            finally:
                work.close()
        finally:
            doc.close()

    def test_analyze_propagates_failure(self):
        """呼び出し側（レシート分割の解析）でも失敗が伝わる。"""
        import pymupdf

        from core.receipt_split import analyze_document

        doc = _make_rotated_crop_doc()
        try:
            orig = pymupdf.TOOLS._insert_contents
            with mock.patch.object(
                    pymupdf.TOOLS, "_insert_contents",
                    self._failing_insert_contents(orig)):
                with self.assertRaises(RuntimeError):
                    analyze_document(doc)
        finally:
            doc.close()


if __name__ == "__main__":
    unittest.main()
