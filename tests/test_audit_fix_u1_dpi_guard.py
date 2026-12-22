# -*- coding: utf-8 -*-
"""監査 R2d A-2 の修正の回帰テスト（2026-12-22）。

_dpi_within_pixel_limit（core/photo_to_pdf.py）の最終フォールバック
追加と極小値ガード。Quick の R2d 再監査で見つかった【低】の指摘：

- 約1e21倍の縦横比（9.79e14×1.06e-6pt）で上限を超過
  （修正前は 24,000,773 画素＝上限 24,000,000 を 773 画素超過。
  Quick の報告値は 24,006,172 画素＝6,172 画素超過で、件数は
  入力の丸め・二次方程式の桁落ちによる浮動小数点誤差の範囲で
  食い違うが、上限を超える欠陥自体は一致して再現した）。
- 約1e30倍の縦横比（1e15×1e-15pt）で判別式の桁落ちにより
  dpi=0.0・0画素の画像になっていた。
- 極小値（height_pt=1e-300pt や 0）で OverflowError／
  ZeroDivisionError が上がっていた。

fitz を使わない純粋な数値検証。PDF ファイルは使わない。
"""
import math
import os
import sys
import unittest
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _THIS_DIR.parent if (_THIS_DIR.name == "tests" or not (_THIS_DIR / "core").is_dir()) else _THIS_DIR
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _pixels(w, h, dpi):
    """切り上げ後の整数画素数の積を返す。"""
    return (math.ceil(w * dpi / 72.0) * math.ceil(h * dpi / 72.0))


class TestR2dA2ExtremeRatio(unittest.TestCase):
    """Quick の反例が修正後は上限以下・1px 以上になること。"""

    def test_ratio_1e21_within_limit(self):
        # 監査 R2d A-2：約1e21倍の縦横比。修正前は上限を超過。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        dpi = _dpi_within_pixel_limit(9.79e14, 1.06e-6, MAX_RENDER_PIXELS)
        self.assertGreater(dpi, 0.0)
        self.assertTrue(math.isfinite(dpi))
        pixels = _pixels(9.79e14, 1.06e-6, dpi)
        self.assertLessEqual(pixels, MAX_RENDER_PIXELS)
        self.assertGreaterEqual(math.ceil(9.79e14 * dpi / 72.0), 1)
        self.assertGreaterEqual(math.ceil(1.06e-6 * dpi / 72.0), 1)

    def test_ratio_1e30_not_zero_pixels(self):
        # 監査 R2d A-2：約1e30倍の縦横比。修正前は dpi=0.0・0画素。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        dpi = _dpi_within_pixel_limit(1e15, 1e-15, MAX_RENDER_PIXELS)
        self.assertGreater(dpi, 0.0)
        self.assertTrue(math.isfinite(dpi))
        pw = math.ceil(1e15 * dpi / 72.0)
        ph = math.ceil(1e-15 * dpi / 72.0)
        self.assertGreaterEqual(pw, 1)
        self.assertGreaterEqual(ph, 1)
        self.assertLessEqual(pw * ph, MAX_RENDER_PIXELS)

    def test_ratio_1e30_tall(self):
        # 縦方向の 1e30 倍も同じく 0 画素にならないこと。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        dpi = _dpi_within_pixel_limit(1e-15, 1e15, MAX_RENDER_PIXELS)
        self.assertGreater(dpi, 0.0)
        self.assertTrue(math.isfinite(dpi))
        pw = math.ceil(1e-15 * dpi / 72.0)
        ph = math.ceil(1e15 * dpi / 72.0)
        self.assertGreaterEqual(pw, 1)
        self.assertGreaterEqual(ph, 1)
        self.assertLessEqual(pw * ph, MAX_RENDER_PIXELS)


class TestR2dA2TinyAndInvalidInputs(unittest.TestCase):
    """極小値・0・負・inf・nan で例外が出ず安全な値を返すこと。"""

    def test_tiny_height_no_exception(self):
        # 修正前は OverflowError（MAX*width/height が inf になり
        # math.floor(inf) で失敗）。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        dpi = _dpi_within_pixel_limit(100.0, 1e-300, MAX_RENDER_PIXELS)
        self.assertGreater(dpi, 0.0)
        self.assertTrue(math.isfinite(dpi))
        self.assertLessEqual(_pixels(100.0, 1e-300, dpi),
                             MAX_RENDER_PIXELS)

    def test_tiny_width_no_exception(self):
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        dpi = _dpi_within_pixel_limit(1e-300, 100.0, MAX_RENDER_PIXELS)
        self.assertGreater(dpi, 0.0)
        self.assertTrue(math.isfinite(dpi))
        self.assertLessEqual(_pixels(1e-300, 100.0, dpi),
                             MAX_RENDER_PIXELS)

    def test_zero_dimensions_no_exception(self):
        # 修正前は ZeroDivisionError。0 幅・0 高のページ自体は
        # 画素を作れないが、例外を上げず有限の正の dpi を返す。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        for w, h in ((0.0, 100.0), (100.0, 0.0), (0.0, 0.0)):
            dpi = _dpi_within_pixel_limit(w, h, MAX_RENDER_PIXELS)
            self.assertGreater(dpi, 0.0)
            self.assertTrue(math.isfinite(dpi))

    def test_negative_dimensions_no_exception(self):
        # 修正前は ValueError（math domain error）。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        for w, h in ((-1.0, 100.0), (100.0, -1.0), (-5.0, -5.0)):
            dpi = _dpi_within_pixel_limit(w, h, MAX_RENDER_PIXELS)
            self.assertGreater(dpi, 0.0)
            self.assertTrue(math.isfinite(dpi))

    def test_nonfinite_dimensions_no_exception(self):
        # 修正前は OverflowError／ValueError。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        for w, h in ((float("inf"), 100.0), (100.0, float("inf")),
                      (float("nan"), 100.0), (100.0, float("nan"))):
            dpi = _dpi_within_pixel_limit(w, h, MAX_RENDER_PIXELS)
            self.assertGreater(dpi, 0.0)
            self.assertTrue(math.isfinite(dpi))

    def test_huge_dimensions_no_exception(self):
        # 1e308 級の寸法でもオーバーフローせずに返すこと。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import _dpi_within_pixel_limit

        for w, h in ((1e308, 1e308), (1e308, 1e-308), (1e-308, 1e308)):
            dpi = _dpi_within_pixel_limit(w, h, MAX_RENDER_PIXELS)
            self.assertGreater(dpi, 0.0)
            self.assertTrue(math.isfinite(dpi))

    def test_nonpositive_max_pixels_no_exception(self):
        # max_pixels が 0 以下の場合、積がそれ以下になる dpi は
        # 存在しないため、達成できる最小の 1px 以下の値を返す。
        from core.photo_to_pdf import _dpi_within_pixel_limit

        for max_pixels in (0, -5):
            dpi = _dpi_within_pixel_limit(100.0, 100.0, max_pixels)
            self.assertGreater(dpi, 0.0)
            self.assertTrue(math.isfinite(dpi))
            self.assertLessEqual(_pixels(100.0, 100.0, dpi), 1)


class TestR2dA2NormalPagesUnchanged(unittest.TestCase):
    """通常ページの挙動が不変であること。"""

    def test_dpi_within_pixel_limit_normal_values(self):
        # R2c 修正後の値と一致すること（53e8079 時点の実測値）。
        from core.photo_to_pdf import _dpi_within_pixel_limit

        self.assertAlmostEqual(
            _dpi_within_pixel_limit(595.0, 842.0, 24_000_000),
            498.3126045437042)
        self.assertAlmostEqual(
            _dpi_within_pixel_limit(4000.0, 4000.0, 24_000_000),
            88.163999911836)
        self.assertAlmostEqual(
            _dpi_within_pixel_limit(14400.0, 14400.0, 24_000_000),
            24.48999997551)

    def test_page_render_dpi_normal_values(self):
        # A4 200.0dpi、4000×4000pt → 64.8、14400pt正方形 18.0dpi。
        from core.photo_to_pdf import page_render_dpi

        self.assertAlmostEqual(page_render_dpi(595.0, 842.0), 200.0)
        self.assertAlmostEqual(page_render_dpi(4000.0, 4000.0), 64.8)
        self.assertAlmostEqual(page_render_dpi(14400.0, 14400.0), 18.0)
        self.assertAlmostEqual(page_render_dpi(595.28, 841.89), 200.0)

    def test_page_render_dpi_floor_kept_for_quick_cases(self):
        # Quick の反例の値では 1e-6 下限を適用しても上限以下に
        # 収まること（下限が保証を壊さないことの数値確認）。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import page_render_dpi

        for w, h in ((9.79e14, 1.06e-6), (1e15, 1e-15)):
            dpi = page_render_dpi(w, h)
            self.assertEqual(dpi, 1e-6)
            self.assertLessEqual(_pixels(w, h, dpi), MAX_RENDER_PIXELS)

    def test_page_render_dpi_floor_does_not_break_limit(self):
        # 1e-6 下限が無条件だと、幅 1.728e15pt 超で上限を超える
        # （修正前は幅 1e16pt で約1.39億画素）。条件付き下限に
        # したため、計算した dpi がそのまま返り上限を守ること。
        from core.geometry import MAX_RENDER_PIXELS
        from core.photo_to_pdf import page_render_dpi

        for w, h in ((1e16, 1e-16), (2e15, 1.0)):
            dpi = page_render_dpi(w, h)
            self.assertLess(dpi, 1e-6)
            self.assertLessEqual(_pixels(w, h, dpi), MAX_RENDER_PIXELS)


class TestR2dA2FallbackHelper(unittest.TestCase):
    """最終フォールバック _one_pixel_dpi が両辺 1px 以下になること。"""

    def test_one_pixel_dpi(self):
        from core.photo_to_pdf import _one_pixel_dpi

        for w, h in ((100.0, 100.0), (595.0, 842.0), (1e8, 0.1),
                      (0.1, 1e8), (1e15, 1e-15), (1e-15, 1e15)):
            dpi = _one_pixel_dpi(w, h)
            self.assertGreater(dpi, 0.0)
            self.assertTrue(math.isfinite(dpi))
            self.assertLessEqual(math.ceil(w * dpi / 72.0), 1)
            self.assertLessEqual(math.ceil(h * dpi / 72.0), 1)


if __name__ == "__main__":
    unittest.main()
