# -*- coding: utf-8 -*-
"""監査 R2d 指摘 A-1 のフォローアップ：_zoom_within_pixel_limit の
極小値ガード（2026-12-22）。

Quick の再監査（R2d）では、A-1 の上限保証自体は正しいと確認された
一方で、極小値での例外が【低】として指摘された。

- 高さ 1e-300pt：MAX_RENDER_PIXELS * width_pt / height_pt が inf に
  なり、math.floor(inf) が OverflowError。
- 高さ 0・幅 0：除算で ZeroDivisionError。両方 0 では最終
  フォールバックの 1.0 / max(...) も ZeroDivisionError。
- 負：math.sqrt(負数) で ValueError（両方負では負の倍率を返す）。
- inf・nan：math.floor(inf/nan) で OverflowError / ValueError。

呼び出し元の _ink_points は rect.width <= 0 or rect.height <= 0 を
先に弾くため、通常の呼び出し経路ではこの例外は起きない。
このガードは関数自体の堅牢化である（下の test_ink_points_guard
も参照）。
"""
import math
import os
import random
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

import fitz

from core.deskew import _ceil_pixels, _ink_points, _zoom_within_pixel_limit
from core.geometry import MAX_RENDER_PIXELS


def _pixels_within_limit(width_pt, height_pt, zoom):
    """返された倍率での切り上げ画素数が上限以下であること。"""
    return (math.ceil(width_pt * zoom)
            * math.ceil(height_pt * zoom)) <= MAX_RENDER_PIXELS


class TestZoomTinyValueGuard(unittest.TestCase):
    """極小値・0・負・inf・nan でも例外を上げず安全な値を返す。"""

    def test_tiny_height_no_exception(self):
        # Quick 指摘の本丸：高さ 1e-300pt で OverflowError だった。
        zoom = _zoom_within_pixel_limit(595.0, 1e-300)
        self.assertTrue(math.isfinite(zoom))
        self.assertGreater(zoom, 0.0)
        self.assertTrue(_pixels_within_limit(595.0, 1e-300, zoom))

    def test_tiny_width_no_exception(self):
        zoom = _zoom_within_pixel_limit(1e-300, 842.0)
        self.assertTrue(math.isfinite(zoom))
        self.assertGreater(zoom, 0.0)
        self.assertTrue(_pixels_within_limit(1e-300, 842.0, zoom))

    def test_tiny_both_no_exception(self):
        zoom = _zoom_within_pixel_limit(1e-300, 1e-300)
        self.assertTrue(math.isfinite(zoom))
        self.assertGreater(zoom, 0.0)
        self.assertTrue(_pixels_within_limit(1e-300, 1e-300, zoom))

    def test_denormal_both_no_exception(self):
        # 1e-300 よりさらに小さい非正規化数でも例外にならないこと。
        zoom = _zoom_within_pixel_limit(1e-320, 1e-320)
        self.assertTrue(math.isfinite(zoom))
        self.assertGreater(zoom, 0.0)

    def test_zero_no_exception(self):
        for w, h in ((595.0, 0.0), (0.0, 842.0), (0.0, 0.0)):
            with self.subTest(w=w, h=h):
                zoom = _zoom_within_pixel_limit(w, h)
                self.assertTrue(math.isfinite(zoom))
                self.assertGreater(zoom, 0.0)
                self.assertTrue(_pixels_within_limit(w, h, zoom))

    def test_negative_no_exception(self):
        for w, h in ((-595.0, 842.0), (595.0, -842.0), (-595.0, -842.0)):
            with self.subTest(w=w, h=h):
                zoom = _zoom_within_pixel_limit(w, h)
                self.assertTrue(math.isfinite(zoom))
                self.assertGreater(zoom, 0.0)

    def test_inf_nan_no_exception(self):
        for w, h in ((math.inf, 842.0), (595.0, math.inf),
                      (math.inf, math.inf), (math.nan, 842.0),
                      (595.0, math.nan), (math.nan, math.nan)):
            with self.subTest(w=w, h=h):
                zoom = _zoom_within_pixel_limit(w, h)
                self.assertTrue(math.isfinite(zoom))
                self.assertGreater(zoom, 0.0)

    def test_huge_width_overflow_no_exception(self):
        # 正の有限値でも中間計算が inf になる場合（1e308pt 級）。
        zoom = _zoom_within_pixel_limit(1e308, 1.0)
        self.assertTrue(math.isfinite(zoom))
        self.assertGreater(zoom, 0.0)
        self.assertTrue(_pixels_within_limit(1e308, 1.0, zoom))


class TestZoomBehaviorUnchanged(unittest.TestCase):
    """上限保証のロジック自体は不変であること。"""

    def test_a4_zoom_unchanged(self):
        # 通常ページ（A4：640×906）の挙動は不変であること。
        zoom = _zoom_within_pixel_limit(640, 906)
        # 旧式の倍率 4117/640＝6.4328125 と 1e-7 以内で一致
        self.assertAlmostEqual(zoom, 6.4328125, delta=1e-7)
        # 切り上げ後の画素数も旧式と同じ 4117×5829
        self.assertEqual(math.ceil(640 * zoom), 4117)
        self.assertEqual(math.ceil(906 * zoom), 5829)
        self.assertLessEqual(4117 * 5829, MAX_RENDER_PIXELS)

    def test_quick_counterexample_exactly_at_limit(self):
        # Quick の反例（1e8×0.1pt）は修正後ちょうど上限になる。
        zoom = _zoom_within_pixel_limit(1e8, 0.1)
        self.assertGreater(zoom, 0.0)
        pixels = math.ceil(1e8 * zoom) * math.ceil(0.1 * zoom)
        self.assertEqual(pixels, MAX_RENDER_PIXELS)

    def test_quick_counterexample_vertical_exactly_at_limit(self):
        # 縦長版（0.1×1e8pt）もちょうど上限になる。
        zoom = _zoom_within_pixel_limit(0.1, 1e8)
        self.assertGreater(zoom, 0.0)
        pixels = math.ceil(0.1 * zoom) * math.ceil(1e8 * zoom)
        self.assertEqual(pixels, MAX_RENDER_PIXELS)


class TestInkPointsCallerGuard(unittest.TestCase):
    """呼び出し元 _ink_points は非正の rect を先に弾く。

    そのため通常の呼び出し経路では _zoom_within_pixel_limit の
    ガードには到達しない。ガードは関数自体の堅牢化である。
    """

    def test_ink_points_zero_size_rect_returns_empty(self):
        class _StubPage:
            rect = fitz.Rect(0, 0, 0, 842)

            def get_pixmap(self, *args, **kwargs):
                raise AssertionError("非正の rect では描画に進まないはず")

        self.assertEqual(_ink_points(_StubPage()), [])


def _clamped_pixels(width_pt, height_pt, zoom):
    """補正込みの切り上げ画素数（_ceil_pixels）での寸法と積。"""
    ew = _ceil_pixels(width_pt, zoom)
    eh = _ceil_pixels(height_pt, zoom)
    return ew, eh, ew * eh


class TestCeilPixelsHelper(unittest.TestCase):
    """_ceil_pixels：アンダーフローした積だけ 1 に補正する。"""

    def test_underflow_product_returns_one(self):
        # 積が float64 の範囲を下回って 0.0 になる場合。
        self.assertEqual(_ceil_pixels(1e-250, 1e-90), 1)
        self.assertEqual(_ceil_pixels(1e-250, 2.4e-83), 1)
        self.assertEqual(_ceil_pixels(1e-165, 1e-165), 1)

    def test_normal_values_unchanged(self):
        self.assertEqual(_ceil_pixels(595.0, 1.0), 595)
        self.assertEqual(_ceil_pixels(0.5, 1.0), 1)
        self.assertEqual(_ceil_pixels(640.0, 6.4328125), 4117)
        self.assertEqual(_ceil_pixels(1e-320, 1.0), 1)

    def test_non_positive_inputs_unchanged(self):
        # 因子が正でない場合は補正しない（そのままの ceil）。
        self.assertEqual(_ceil_pixels(0.0, 1.0), 0)
        self.assertEqual(_ceil_pixels(-5.0, 1.0), -5)
        self.assertEqual(_ceil_pixels(5.0, 0.0), 0)
        self.assertEqual(_ceil_pixels(-5.0, -1.0), 5)


class TestZoomUnderflowClamp(unittest.TestCase):
    """監査 R2e【中】：極端な縦横比で短辺が 0 画素になる欠陥の修正。

    Quick の反例（w=1e90, h=1e-250 および w=10^165pt, h=10^-165pt、
    両方向）では、短辺の ceil がアンダーフローで 0 になっていた。
    修正後は関数の計算する画素数（_ceil_pixels による補正込み）が
    両辺とも 1px 以上・積が上限以下になる。
    """

    QUICK_CASES = (
        (1e90, 1e-250), (1e-250, 1e90),
        (10.0 ** 165, 10.0 ** -165), (10.0 ** -165, 10.0 ** 165),
    )

    def test_quick_counterexamples_both_directions(self):
        for w, h in self.QUICK_CASES:
            with self.subTest(w=w, h=h):
                zoom = _zoom_within_pixel_limit(w, h)
                self.assertTrue(math.isfinite(zoom))
                self.assertGreater(zoom, 0.0)
                ew, eh, product = _clamped_pixels(w, h, zoom)
                self.assertGreaterEqual(ew, 1)
                self.assertGreaterEqual(eh, 1)
                self.assertLessEqual(product, MAX_RENDER_PIXELS)

    def test_quick_counterexample_raw_short_side_underflow_known_limitation(self):
        """生の float 積が 0.0 になることは既知の制限として記録する。

        縦横比 1e340（w=1e90, h=1e-250）では、長辺を上限内に収める
        倍率では短辺の積が float64 の最小値（約 5e-324）を下回り、
        どんな倍率でも生の積は 0.0 になる。関数の計算する画素数は
        補正で 1 になるが、fitz が実際に描画する pixmap の寸法は
        この関数の制御外である。
        """
        zoom = _zoom_within_pixel_limit(1e90, 1e-250)
        self.assertEqual(1e-250 * zoom, 0.0)
        # 補正込みの計算画素数は 1。
        self.assertEqual(_ceil_pixels(1e-250, zoom), 1)

    def test_boundary_ratio_pairs(self):
        # 理論的境界（約 5e330）ぎりぎりの縦横比でも計算画素数の保証が立つ。
        for w, h in ((1e200, 1e-130), (1e-130, 1e200),
                      (1e200, 1e200), (1e-200, 1e-200)):
            with self.subTest(w=w, h=h):
                zoom = _zoom_within_pixel_limit(w, h)
                self.assertTrue(math.isfinite(zoom))
                self.assertGreater(zoom, 0.0)
                ew, eh, product = _clamped_pixels(w, h, zoom)
                self.assertGreaterEqual(ew, 1)
                self.assertGreaterEqual(eh, 1)
                self.assertLessEqual(product, MAX_RENDER_PIXELS)

    def test_random_sweep_wide_range_no_violation(self):
        """対数一様 1e-200〜1e200pt、縦横比 1e330 まで、6000ケース。

        各辺は ±200 桁の対数一様、縦横比は理論的境界（約 5e330）の
        手前（1e330）までに収める。境界を超える領域は、float64 で
        は短辺を 0 にせず長辺を上限内に収める倍率自体が存在しない
        ため対象外とする。違反（補正込みの寸法 <1、積 > 上限）は 0 件。
        """
        rng = random.Random(20261222)
        cases = 6000
        max_log_ratio = 0.0
        near_boundary = 0
        violations = []
        for _ in range(cases):
            log_w = rng.uniform(-200.0, 200.0)
            log_h = rng.uniform(max(-200.0, log_w - 330.0),
                                min(200.0, log_w + 330.0))
            w, h = 10.0 ** log_w, 10.0 ** log_h
            log_ratio = abs(log_w - log_h)
            max_log_ratio = max(max_log_ratio, log_ratio)
            if log_ratio > 300.0:
                near_boundary += 1
            zoom = _zoom_within_pixel_limit(w, h)
            if not (math.isfinite(zoom) and zoom > 0.0):
                violations.append((w, h, "zoom not finite positive"))
                continue
            ew, eh, product = _clamped_pixels(w, h, zoom)
            if ew < 1 or eh < 1 or product > MAX_RENDER_PIXELS:
                violations.append((w, h, (ew, eh, product)))
        # 掃引が破綻点の桁数まで届いていることの裏付け。
        self.assertGreater(max_log_ratio, 320.0)
        self.assertGreaterEqual(near_boundary, 50)
        self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
