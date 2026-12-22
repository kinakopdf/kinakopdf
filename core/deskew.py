# -*- coding: utf-8 -*-
"""傾き補正（deskew）: 傾いたページの角度検出と、まっすぐに戻す補正。

スキャンや FAX で傾いてしまったページを対象にする。

- 角度検出は2系統:
  1. 文字データ入りページ: テキスト行の方向ベクトル（get_text の dir）
     から傾きを推定する。高速で高精度。
  2. 画像だけのページ: 低解像度に描画して二値化し、投影プロファイル法
     （角度を少しずつ変えて、行方向へ射影した濃淡ヒストグラムの
     二乗和が最大になる角度を探索）で推定する。純 Python で実装し、
     縮小画像＋インク画素のみを対象にして速度を確保する。
- 補正は show_pdf_page の任意角度 rotate（keep_proportion=True で
  角度が正確に出ることを実測済み）を使い、ページ内容を中心まわりに
  逆回転させて同じ大きさの新しいページに貼る。ベクタ・文字データは
  保たれる。端の内容が切れないよう、回転後の内容全体がページ内に
  収まる倍率（フィット倍率＝カバー倍率の逆数）まで縮小して収める。
  以前は白い三角を消すために拡大（カバー）していたが、小さい伝票
  など端まで印刷がある原稿で端が消えるため、縮小方式に変更した
  （2026-11-24、MIWA の実機報告）。周囲に白い余白が出るが、
  内容は一切欠けない。
- 角度の符号は「画面上で時計回りを正」とする PyMuPDF 座標系
  （get_text の行 dir の atan2）で統一する。検出値がそのまま
  show_pdf_page の rotate 引数になる（rotate=r で行の角度が -r
  変わるため、検出角 a に対して rotate=a で相殺される）。

前提: 対象ページは回転（/Rotate）が remove_rotation() で正規化
済みであること（呼び出し側の作業用コピーが担当する）。
"""
import math

import fitz

from core.geometry import FITZ_LOCK, MAX_RENDER_PIXELS, normalize_page_rotation

# 画像検出で描画する横幅（px）。小さいほど速く、大きいほど精密。
_IMAGE_TARGET_WIDTH = 640
# 画像検出の探索範囲（度）と刻み。
_IMAGE_SEARCH_RANGE = 5.0
_IMAGE_COARSE_STEP = 0.25
_IMAGE_FINE_STEP = 0.05
_IMAGE_FINE_SPAN = 0.3
# これ未満のインク画素数では検出不能とみなす。
_IMAGE_MIN_INK = 300
# 投影計算に使うインク画素数の上限（間引き）。
_IMAGE_MAX_POINTS = 60000
# テキスト検出で「行」とみなす角度の上限（縦書き等を除外）。
_TEXT_MAX_LINE_ANGLE = 20.0


def detect_skew_from_text(page):
    """テキスト行の方向から傾き（度）を推定する。推定できなければ None。

    行ごとに dir の角度を取り、文字数で重み付けした中央値を返す。
    水平から大きく外れた行（縦書き・図中の文字など）は除外する。
    行が2行未満のページでは推定しない（画像検出に委ねる）。
    """
    try:
        data = page.get_text("dict")
    except Exception:
        return None
    samples = []  # (angle_deg, weight)
    for block in data.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            dx, dy = line.get("dir", (1.0, 0.0))
            ang = math.degrees(math.atan2(dy, dx))
            if abs(ang) > _TEXT_MAX_LINE_ANGLE:
                continue
            text = "".join(
                span.get("text", "") for span in line.get("spans", []))
            weight = max(1.0, float(len(text.strip())))
            samples.append((ang, weight))
    if len(samples) < 2:
        return None
    samples.sort(key=lambda s: s[0])
    total = sum(w for _, w in samples)
    acc = 0.0
    for ang, w in samples:
        acc += w
        if acc >= total / 2.0:
            return round(ang, 2)
    return round(samples[-1][0], 2)


def _otsu_threshold(samples, step=7):
    """グレースケール画素列から大津法で二値化の閾値を求める。"""
    hist = [0] * 256
    for i in range(0, len(samples), step):
        hist[samples[i]] += 1
    total = sum(hist)
    if total == 0:
        return 128
    sum_all = sum(i * hist[i] for i in range(256))
    sum_b = 0
    w_b = 0
    max_var = -1.0
    thr = 128
    for i in range(256):
        w_b += hist[i]
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += i * hist[i]
        m_b = sum_b / w_b
        m_f = (sum_all - sum_b) / w_f
        var = w_b * w_f * (m_b - m_f) ** 2
        if var > max_var:
            max_var = var
            thr = i
    return thr


def _fallback_zoom(width_pt, height_pt):
    """上限を守る安全な倍率。両辺とも 1px 以下になる倍率を返す。

    長辺が正の有限値なら 1.0 / 長辺（既存の最終フォールバックと
    同じ考え方）。長辺が 0・負・inf・nan の場合や、1.0 / 長辺が
    浮動小数点の範囲を超える場合は 1.0 を返す（描画する意味の
    ある寸法がないため、例外を上げないことを優先する）。
    """
    longest = max(width_pt, height_pt)
    if math.isfinite(longest) and longest > 0:
        zoom = 1.0 / longest
        if math.isfinite(zoom) and zoom > 0:
            return zoom
    return 1.0


def _ceil_pixels(length_pt, zoom):
    """長さ pt × 倍率の切り上げ画素数（アンダーフロー補正付き）。

    length_pt > 0 かつ zoom > 0 なら真の積は正で、正確な算術での
    ceil は 1 以上になる。float64 の積がアンダーフローして 0.0 に
    なった場合だけ math.ceil が 0 を返すので、その場合は 1 に補正
    する。補正は正確な算術の答えと一致する（化粧ではない）。
    length_pt <= 0 または zoom <= 0 の場合は補正せず、そのままの
    ceil を返す（画素数として意味を持たない入力のため）。
    """
    n = math.ceil(length_pt * zoom)
    if n == 0 and length_pt > 0 and zoom > 0:
        return 1
    return n


def _zoom_within_pixel_limit(width_pt, height_pt):
    """整数寸法（切り上げ）の積が MAX_RENDER_PIXELS 以下になる倍率を返す。

    整数の目標画素数 (tw, th) を先に決めてから倍率を出す。
    tw は縦横比から決めるが MAX_RENDER_PIXELS で頭打ちにし、
    th = MAX_RENDER_PIXELS // tw とするため、tw * th <= MAX が
    常に成り立つ。倍率は min(tw / w, th / h) とするので、切り上げ
    後の寸法はそれぞれ tw, th 以下に収まり、積も上限以下になる。

    旧式（監査 R2 A-1）は tw を頭打ちにせず、th = max(1, MAX // tw)
    としていたため、極端な横長（例：幅 1e8pt・高さ 0.1pt）では
    tw が上限を超えたまま th = 1 になり、tw * th が上限の 6.45 倍
    になっていた。倍率が幅側で決まると高さの切り上げが 1 になり、
    積がそのまま上限を超える。

    浮動小数点の丸めで切り上げ寸法が tw / th を 1 だけ超える
    ことがあるため、わずかに絞ってから整数寸法で確認し、超えて
    いれば下げ直す（確認ループ）。通常のページでは最初の確認で
    通るため、挙動は変わらない。

    極小値・0・負・inf・nan のガード（監査 R2d A-1）：
    呼び出し元の _ink_points は rect.width <= 0 or rect.height <= 0
    を先に弾くため、通常の呼び出し経路ではここには来ない。
    それでも関数単体で呼ばれたときに例外を上げないよう、入口で
    非正・非有限の入力を弾き、計算中のオーバーフロー（例：
    高さ 1e-300pt で MAX * w / h が inf になり math.floor(inf)
    が OverflowError、0 での除算で ZeroDivisionError）も拾って
    安全なフォールバック倍率を返す。

    切り上げ画素数のアンダーフロー補正（監査 R2e）：
    確認ループの画素数は _ceil_pixels で計算する。両辺とも正の
    入力では真の画素数は正で、正確な算術での ceil は 1 以上に
    なる。float64 の積がアンダーフローして 0.0 になった場合だけ
    ceil が 0 を返すので、その場合は 1 に補正する。補正は正確な
    算術の答えと一致する。ここでの保証は「この関数の計算する画素
    数」についてのもので、fitz が実際に描画する pixmap の寸法
    までは制御できない。縦横比が約 5e330 を超えると、float64 で
    は短辺の積を 0 にせず長辺を上限内に収める倍率自体が存在し
    ないため、その領域では実際の描画寸法はこの保証の範囲外である。
    """
    # 入口ガード：非正・非有限の入力は計算に入れない。
    if (not math.isfinite(width_pt) or not math.isfinite(height_pt)
            or width_pt <= 0 or height_pt <= 0):
        return _fallback_zoom(width_pt, height_pt)
    try:
        target_w = int(math.floor(
            math.sqrt(MAX_RENDER_PIXELS * width_pt / height_pt)))
        # 極端な横長では target_w が上限を超える。頭打ちにして
        # th = 1 とし、tw * th <= MAX を保つ。
        target_w = max(1, min(target_w, MAX_RENDER_PIXELS))
        target_h = max(1, MAX_RENDER_PIXELS // target_w)
        zoom = min(target_w / width_pt, target_h / height_pt)
        # 丸めで切り上げ寸法が目標を 1 だけ超えないよう、わずかに絞る。
        zoom *= (1.0 - 1e-9)
        for _ in range(4):
            est_w = _ceil_pixels(width_pt, zoom)
            est_h = _ceil_pixels(height_pt, zoom)
            if est_w * est_h <= MAX_RENDER_PIXELS:
                return zoom
            zoom *= MAX_RENDER_PIXELS / (est_w * est_h)
            if not (zoom > 0.0) or not math.isfinite(zoom):
                # 縮小で倍率が 0・非有限になった。理論的境界（縦横比
                # 約 5e330）を超える領域では収束しないため、ループを
                # 抜けてフォールバック倍率へ。
                break
    except (OverflowError, ValueError, ZeroDivisionError):
        # 極小値（例：1e-300pt 級）などで中間計算が inf・nan に
        # なった場合。倍率の上限保証ではなく計算の堅牢化のため、
        # ここでは安全なフォールバック倍率を返す。
        return _fallback_zoom(width_pt, height_pt)
    # ここには到達しないはずだが、念のため解像度を捨ててでも
    # 上限を守る倍率に落とす（両辺とも 1px 以下になる）。
    return _fallback_zoom(width_pt, height_pt)


def _ink_points(page):
    """ページを低解像度グレースケールで描画し、インク画素の (x, y) を返す。

    横幅は 640px を目安にするが、縦長ページでは高さが際限なく
    伸びて巨大な pixmap になる（監査 U1a A-1：10×3600pt で
    640×230400＝147.5MB）。そのため総画素数が既存の汎用上限
    MAX_RENDER_PIXELS を超えないよう、必要なら倍率をさらに
    下げる。幅・高さの比率は保つので、傾き検出の精度は
    縮小分だけ粗くなるが、投影プロファイル法は間引き済みの
    インク画素（最大6万点）で動くため実用上の影響は小さい。
    極端な縦横比では4回の下げ直しで収束しないことがあるため、
    収束しなかった場合は整数寸法から直接倍率を計算し直し、
    上限以下になることを保証する（監査 R2 A-1）。
    """
    rect = page.rect
    if rect.width <= 0 or rect.height <= 0:
        return []
    zoom = _IMAGE_TARGET_WIDTH / rect.width
    # pixmap の寸法は切り上げの整数になるため、浮動小数点の見積もり
    # だけでは上限をわずかに超えることがある。整数寸法で確認し、
    # 超える場合は倍率を下げ直す（数回で収まる）。
    for _ in range(4):
        est_w = math.ceil(rect.width * zoom)
        est_h = math.ceil(rect.height * zoom)
        if est_w * est_h <= MAX_RENDER_PIXELS:
            break
        zoom *= math.sqrt(MAX_RENDER_PIXELS / (est_w * est_h))
    # 極端な縦横比では切り上げの分だけ収束が遅れ、4回では上限内に
    # 収まらないことがある（監査 R2 A-1：1:100000 で 24,194,400画素）。
    # その場合は整数寸法から直接倍率を計算し直し、上限以下になる
    # ことを保証する。通常のページでは上のループで収まるため、
    # ここは通らない。
    est_w = math.ceil(rect.width * zoom)
    est_h = math.ceil(rect.height * zoom)
    if est_w * est_h > MAX_RENDER_PIXELS:
        zoom = min(zoom, _zoom_within_pixel_limit(rect.width, rect.height))
    with FITZ_LOCK:
        pix = page.get_pixmap(
            matrix=fitz.Matrix(zoom, zoom),
            colorspace=fitz.csGRAY, alpha=False)
    w, h, samples = pix.width, pix.height, pix.samples
    thr = _otsu_threshold(samples)
    pts = []
    for y in range(h):
        base = y * w
        row = samples[base:base + w]
        for x in range(w):
            if row[x] < thr:
                pts.append((x, y))
    if len(pts) > _IMAGE_MAX_POINTS:
        stride = len(pts) // _IMAGE_MAX_POINTS + 1
        pts = pts[::stride]
    return pts


def _projection_score(pts, ang_deg):
    """角度 ang_deg の行方向へ射影したヒストグラムの二乗和。

    文字の行がその角度に揃っているほど、射影が特定の行へ集中して
    スコアが大きくなる。
    """
    a = math.radians(ang_deg)
    sa, ca = math.sin(a), math.cos(a)
    bins = {}
    for x, y in pts:
        t = int(round(y * ca - x * sa))
        bins[t] = bins.get(t, 0) + 1
    return sum(c * c for c in bins.values())


def detect_skew_from_image(page):
    """投影プロファイル法で傾き（度）を推定する。推定できなければ None。

    ±5° を粗く（0.25°刻み）探索し、最良角度の周辺を細かく
    （0.05°刻み）詰める二段探索。
    """
    pts = _ink_points(page)
    if len(pts) < _IMAGE_MIN_INK:
        return None
    best_ang, best_score = 0.0, -1
    ang = -_IMAGE_SEARCH_RANGE
    while ang <= _IMAGE_SEARCH_RANGE + 1e-9:
        score = _projection_score(pts, ang)
        if score > best_score:
            best_score, best_ang = score, ang
        ang += _IMAGE_COARSE_STEP
    ang = best_ang - _IMAGE_FINE_SPAN
    end = best_ang + _IMAGE_FINE_SPAN
    while ang <= end + 1e-9:
        score = _projection_score(pts, ang)
        if score > best_score:
            best_score, best_ang = score, ang
        ang += _IMAGE_FINE_STEP
    return round(best_ang, 2)


def detect_page_skew(page):
    """ページの傾きを検出する。(角度, 方式) を返し、検出不能なら (None, None)。

    方式は "text"（文字データから）または "image"（画像解析）。
    文字データで推定できるページはそちらを優先する。
    """
    angle = detect_skew_from_text(page)
    if angle is not None:
        return angle, "text"
    angle = detect_skew_from_image(page)
    if angle is not None:
        return angle, "image"
    return None, None


def cover_scale(width, height, angle_deg):
    """回転した内容がページ全体を覆うために必要な拡大倍率。

    中心まわりに angle_deg 回転させた (width, height) の矩形が、
    元と同じ大きさの矩形を完全に覆うための最小倍率。
    補正ではこの逆数をフィット倍率として使い、内容全体が
    ページ内に収まるよう縮小する（端を欠けさせないため）。
    """
    th = math.radians(abs(angle_deg))
    if th == 0.0:
        return 1.0
    return math.cos(th) + max(width / height, height / width) * math.sin(th)


def build_deskewed_pages_doc(doc, page_indices, angles):
    """指定ページを傾き補正した、新しい文書を返す（呼び出し側が所有）。

    page_indices と angles は同じ長さの並行リストで、返り値の文書は
    その順序で補正済みページを持つ。angles[i] は page_indices[i] の
    検出傾き（度）で、内容は逆向きに回転してまっすぐになる。
    ページの大きさは元のまま。ベクタ・文字データは保たれる
    （show_pdf_page で元ページをそのまま貼るため）。

    - 回転付きページは remove_rotation() で表示どおりに正規化して
      から貼る（結合処理と同じ扱い）。
    - 角度が 0 のページはそのままコピーする。
    - 元文書は変更しない。
    """
    if len(page_indices) != len(angles):
        raise ValueError("page_indices と angles の長さが一致しません")
    with FITZ_LOCK:
        for idx in page_indices:
            if not (0 <= idx < len(doc)):
                raise ValueError(f"ページ番号が範囲外です: {idx}")

        # 回転を正規化した作業用コピー（元文書は触らない）
        work = fitz.open()
        try:
            for idx in page_indices:
                work.insert_pdf(doc, from_page=idx, to_page=idx)
            for page in work:
                normalize_page_rotation(page)

            out = fitz.open()
            try:
                for pos, angle in enumerate(angles):
                    src_page = work[pos]
                    rect = src_page.rect
                    w, h = rect.width, rect.height
                    angle = float(angle)
                    if abs(angle) < 1e-9:
                        out.insert_pdf(work, from_page=pos, to_page=pos)
                        continue
                    page = out.new_page(width=w, height=h)
                    th = math.radians(abs(angle))
                    cos_t, sin_t = math.cos(th), math.sin(th)
                    # 回転後の外接矩形をフィット倍率（カバー倍率の
                    # 逆数）で縮めた貼り付け先。keep_proportion=True
                    # のため、この矩形いっぱいに外接矩形がフィットし、
                    # 内容全体がページ内に収まって端が欠けない。
                    fit = 1.0 / cover_scale(w, h, angle)
                    bw = (w * cos_t + h * sin_t) * fit
                    bh = (w * sin_t + h * cos_t) * fit
                    cx, cy = w / 2.0, h / 2.0
                    target = fitz.Rect(
                        cx - bw / 2.0, cy - bh / 2.0,
                        cx + bw / 2.0, cy + bh / 2.0)
                    page.show_pdf_page(
                        target, work, pos,
                        rotate=angle, keep_proportion=True)
                return out
            except Exception:
                out.close()
                raise
        finally:
            work.close()
