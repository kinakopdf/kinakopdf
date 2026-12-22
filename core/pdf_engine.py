# -*- coding: utf-8 -*-
"""PDF物理墨消し・注釈焼き込み・残存検証・アトミック保存エンジン"""
import copy
import math
import os
import re
import shutil
import sys
import tempfile
import uuid

import fitz

from core import (
    ERASE_WIDTH,
    HIGHLIGHT_OPACITY,
    TEXT_LINE_SPACING,
    annotation_to_erase_rects,
    clip_stroke_by_rects,
    split_text_only_redact_raw_rects,
    get_later_user_erase_rects,
    is_rect_substantially_erased,
    logger,
)
from core.geometry import (
    DEFAULT_COLOR,
    DRAW_WIDTH,
    FITZ_LOCK,
    JAPANESE_FONT,
    TEXT_FONT_SIZE,
    estimate_text_bbox_in_pdf,
    get_crop_outside_rects,
    get_effective_cropbox,
    normalize_page_rotation,
    raw_pdf_to_view_point,
    raw_rect_to_view_rect,
)


# ---------------------------------------------------------------------------
# 縁取り付き文字（Tr != 0）の線幅修復
#
# Antenna House 系の印刷ドライバは、見出しなどを「2 Tr（塗り＋縁取り）」で
# 描き、縁取りの線幅は BT ブロックの外で設定する。MuPDF の
# apply_redactions はページの描画命令を組み直すときに、その線幅との
# 対応を保持できず、罫線用などの別の線幅と組み合わせてしまうため、
# 削除していない見出しまで太字のように見えてしまう（2026-12-02 実ファイル
# で確認: 有効線幅 0.2183 が 1.32 に化け、見出しの暗ピクセルが約28%増）。
# そこで組み直しの前に「Tr != 0 のテキストブロックごとの有効線幅」を
# 記録し、組み直し後に各ブロックの先頭へ同じ線幅を戻す。
# 対応付けが少しでも疑わしい場合は何もしない（従来動作のまま）。
# 対象はページ自身のコンテンツストリームのみ（フォームXObject内は対象外）。
# ---------------------------------------------------------------------------

_CONTENT_WS = b" \t\r\n\f\x00"
_CONTENT_DELIMS = b"()<>[]{}/%"


def _scan_content_tokens(data):
    """コンテンツストリームのトークンを (開始, 終了, 種別, 値) で列挙する。

    種別は 'num' / 'name' / 'op' / 'str' / 'arr' / 'punct'。
    文字列・16進文字列・配列の中身は読み飛ばす（配列は丸ごと1トークン）。
    """
    tokens = []
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        if c in _CONTENT_WS:
            i += 1
            continue
        if c == 0x25:  # % コメント
            j = data.find(b"\n", i)
            i = n if j < 0 else j + 1
            continue
        start = i
        if c == 0x28:  # ( ... ) リテラル文字列
            depth = 1
            i += 1
            while i < n and depth:
                ch = data[i]
                if ch == 0x5C:
                    i += 2
                    continue
                if ch == 0x28:
                    depth += 1
                elif ch == 0x29:
                    depth -= 1
                i += 1
            tokens.append((start, i, "str", None))
            continue
        if c == 0x3C:  # < 16進文字列 or << 辞書開始
            if data[i:i + 2] == b"<<":
                tokens.append((start, i + 2, "punct", "<<"))
                i += 2
                continue
            j = data.find(b">", i)
            i = n if j < 0 else j + 1
            tokens.append((start, i, "str", None))
            continue
        if c == 0x3E:  # >>
            if data[i:i + 2] == b">>":
                tokens.append((start, i + 2, "punct", ">>"))
                i += 2
                continue
            tokens.append((start, i + 1, "punct", ">"))
            i += 1
            continue
        if c == 0x5B:  # [ 配列（中身は読み飛ばす）
            depth = 1
            i += 1
            while i < n and depth:
                ch = data[i]
                if ch == 0x28:
                    d2 = 1
                    i += 1
                    while i < n and d2:
                        cc = data[i]
                        if cc == 0x5C:
                            i += 2
                            continue
                        if cc == 0x28:
                            d2 += 1
                        elif cc == 0x29:
                            d2 -= 1
                        i += 1
                    continue
                if ch == 0x3C and data[i:i + 2] != b"<<":
                    j = data.find(b">", i)
                    i = n if j < 0 else j + 1
                    continue
                if ch == 0x5B:
                    depth += 1
                elif ch == 0x5D:
                    depth -= 1
                i += 1
            tokens.append((start, i, "arr", None))
            continue
        if c == 0x5D:
            tokens.append((start, i + 1, "punct", "]"))
            i += 1
            continue
        if c == 0x2F:  # /名前
            i += 1
            while i < n and data[i] not in _CONTENT_WS and data[i] not in _CONTENT_DELIMS:
                i += 1
            tokens.append((start, i, "name", data[start + 1:i].decode("latin-1")))
            continue
        i += 1
        while i < n and data[i] not in _CONTENT_WS and data[i] not in _CONTENT_DELIMS:
            i += 1
        raw = data[start:i]
        try:
            tokens.append((start, i, "num", float(raw)))
        except ValueError:
            tokens.append((start, i, "op", raw.decode("latin-1")))
    return tokens


def _collect_stroked_text_blocks(data):
    """Tr != 0 を使うテキストブロックを出現順に集める。

    各要素: {"font", "size", "pos", "width", "bt_end",
             "et_end", "width_at_et", "has_inner_w"}
    pos はブロック内の最初の Td/TD の移動量（なければ Tm の平行移動分）。
    width は Tr 実行時点の有効線幅。
    et_end は ET トークンの終了位置、width_at_et は ET 時点の有効線幅、
    has_inner_w は BT〜ET 内で w が実行されたかどうか（修復で挿入した
    線幅がブロック外へ漏れるのを防ぐために使う）。
    """
    blocks = []
    width = 1.0
    width_stack = []
    font_name, font_size = None, None
    operands = []
    cur = None
    for (_start, end, kind, val) in _scan_content_tokens(data):
        if kind != "op":
            operands.append((kind, val))
            continue
        op = val
        if op == "q":
            width_stack.append(width)
        elif op == "Q":
            if width_stack:
                width = width_stack.pop()
        elif op == "w":
            if operands and operands[-1][0] == "num":
                width = operands[-1][1]
                if cur is not None:
                    cur["has_inner_w"] = True
        elif op == "BT":
            cur = {"font": font_name, "size": font_size, "pos": None,
                   "pos_tm": None, "width": None, "tr": 0.0, "bt_end": end,
                   "et_end": None, "width_at_et": None, "has_inner_w": False}
        elif op == "ET":
            if cur is not None and cur["tr"]:
                if cur["pos"] is None:
                    cur["pos"] = cur["pos_tm"]
                del cur["pos_tm"]
                cur["et_end"] = end
                cur["width_at_et"] = width
                blocks.append(cur)
            cur = None
        elif op == "Tf":
            if len(operands) >= 2 and operands[-2][0] == "name" \
                    and operands[-1][0] == "num":
                font_name, font_size = operands[-2][1], operands[-1][1]
                if cur is not None:
                    cur["font"], cur["size"] = font_name, font_size
        elif op == "Tr":
            if operands and operands[-1][0] == "num":
                tr_val = operands[-1][1]
                if cur is not None:
                    cur["tr"] = tr_val
                    if tr_val and cur["width"] is None:
                        cur["width"] = width
        elif op in ("Td", "TD"):
            if cur is not None and cur["pos"] is None and len(operands) >= 2 \
                    and operands[-2][0] == "num" and operands[-1][0] == "num":
                cur["pos"] = (operands[-2][1], operands[-1][1])
        elif op == "Tm":
            if cur is not None and cur["pos_tm"] is None and len(operands) >= 6 \
                    and all(o[0] == "num" for o in operands[-6:]):
                cur["pos_tm"] = (operands[-2][1], operands[-1][1])
        operands = []
    return blocks


def _capture_stroked_text_blocks(page):
    """組み直し前のページから Tr != 0 ブロックを記録する（失敗時は空）。"""
    try:
        doc = page.parent
        if doc is None:
            return []
        xrefs = page.get_contents()
        if not xrefs:
            return []
        data = b"\n".join(doc.xref_stream(x) for x in xrefs)
        return _collect_stroked_text_blocks(data)
    except Exception:
        return []


def _stroked_blocks_compatible(before, after):
    if before["font"] != after["font"]:
        return False
    if before["size"] is None or after["size"] is None:
        return False
    if abs(before["size"] - after["size"]) > 0.01:
        return False
    bp, ap = before["pos"], after["pos"]
    if bp is not None and ap is not None:
        if abs(bp[0] - ap[0]) > 0.05 or abs(bp[1] - ap[1]) > 0.05:
            return False
    return True


def _repair_stroked_text_widths(page, before_blocks):
    """組み直し後のストリームへ、記録した線幅を各ブロック先頭へ戻す。

    組み直し後の全ブロックが、記録側の部分列として（順序・フォント・
    サイズ・位置が）対応づけられた場合だけ書き換える。それ以外は
    何もしない。削除対象自体が縁取り文字だった場合は、記録側に
    余りが出るが、それは正常として扱う。
    """
    if not before_blocks:
        return
    try:
        doc = page.parent
        if doc is None:
            return
        xrefs = page.get_contents()
        if not xrefs:
            return
        data = b"\n".join(doc.xref_stream(x) for x in xrefs)
        after_blocks = _collect_stroked_text_blocks(data)
        if not after_blocks or len(after_blocks) > len(before_blocks):
            return
        inserts = []
        bi = 0
        for after in after_blocks:
            matched = None
            while bi < len(before_blocks):
                cand = before_blocks[bi]
                bi += 1
                if _stroked_blocks_compatible(cand, after):
                    matched = cand
                    break
            if matched is None:
                return
            w = matched["width"]
            if w is None or not (0.0 <= w <= 100.0):
                return
            inserts.append((after["bt_end"], f" {w:.6g} w".encode("latin-1")))
            # BT の外で設定された線幅を復元する場合、その線幅は ET の
            # 後にも残ってしまう（q ... Q で囲まれていないため）。
            # ブロック内で w が実行されておらず、ET 時点の線幅が復元値と
            # 違う場合は、ET の直後に元の線幅を挿入して後続の罫線等が
            # 細く化けないようにする。ET の直後へ入れることで、後続に
            # 別の w が指定されている場合はそちらが勝つ（意図的な線幅を
            # 上書きしない）。ET の直後の w の後ろへ入れてはならない。
            width_at_et = after.get("width_at_et")
            if (
                not after.get("has_inner_w")
                and width_at_et is not None
                and after.get("et_end") is not None
                and abs(width_at_et - w) > 1e-6
            ):
                inserts.append(
                    (after["et_end"], f" {width_at_et:.6g} w".encode("latin-1"))
                )
        for pos, payload in sorted(inserts, reverse=True):
            data = data[:pos] + payload + data[pos:]
        doc.update_stream(xrefs[0], data)
        for x in xrefs[1:]:
            doc.update_stream(x, b"")
    except Exception:
        logger.debug("Stroked text width repair skipped", exc_info=True)


# PDF の日付文字列（D:YYYYMMDDHHmmSS + 任意のタイムゾーン）。
# embfile_info() が返す creationDate / modDate の形式。
_PDF_DATE_RE = re.compile(r"^D:\d{14}(?:Z|[+-]\d{2}'\d{2}')?$")


def embedded_file_stream_xrefs(doc):
    """Type が /EmbeddedFile のストリームの xref をすべて返す。

    embfile_add() には作成日・更新日を指定する引数がなく、追加した
    添付ファイルの日付は追加時点になる。日付を書き戻すには対象の
    EmbeddedFile ストリームの xref が要るため、追加前後の集合の差で
    特定する。
    """
    found = set()
    try:
        for xref in range(1, doc.xref_length()):
            try:
                _kind, value = doc.xref_get_key(xref, "Type")
            except Exception:
                continue
            if value == "/EmbeddedFile":
                found.add(xref)
    except Exception:
        pass
    return found


def restore_embfile_dates(doc, stream_xref, info):
    """EmbeddedFile ストリームの /Params に作成日・更新日を書き戻す。

    embfile_info() が返した creationDate / modDate を、添付ファイル
    本体（EmbeddedFile ストリーム辞書の /Params）の /CreationDate /
    /ModDate に xref_set_key で書き戻す。日付は Filespec 辞書ではなく
    EmbeddedFile ストリームの /Params に置かれる。
    形式が PDF の日付文字列でないものは書き込まない。書き戻しに
    失敗しても例外を上げない（日付が追加時点になるだけの従来の
    挙動に戻る）。
    """
    if not stream_xref or not info:
        return False
    restored = False
    for key, pdf_key in (("creationDate", "Params/CreationDate"),
                         ("modDate", "Params/ModDate")):
        value = info.get(key)
        if not value or not _PDF_DATE_RE.match(str(value)):
            continue
        try:
            doc.xref_set_key(stream_xref, pdf_key, "(%s)" % value)
            restored = True
        except Exception:
            pass
    return restored


class PDFDocumentManager:

    @staticmethod
    def _raw_rects_to_view_rects(page, raw_rects):
        page_bound = page.rect
        view_rects = []
        for raw_r in raw_rects:
            vr = raw_rect_to_view_rect(page, raw_r)
            vr &= page_bound
            if not vr.is_empty:
                view_rects.append(vr)
        return view_rects

    @staticmethod
    def _collect_surviving_char_bboxes(page, view_rects, pad=0.1, tol=0.35):
        if not view_rects:
            return []

        expanded_vrs = [
            fitz.Rect(vr.x0 - tol, vr.y0 - tol, vr.x1 + tol, vr.y1 + tol)
            for vr in view_rects
        ]
        char_bboxes = []
        raw_dict = page.get_text("rawdict")
        for block in raw_dict.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    for ch in span.get("chars", []):
                        c_str = ch.get("c", "").strip()
                        if not c_str:
                            continue
                        bbox = fitz.Rect(ch["bbox"])
                        center = fitz.Point(
                            (bbox.x0 + bbox.x1) / 2.0,
                            (bbox.y0 + bbox.y1) / 2.0,
                        )
                        if any(evr.contains(center) for evr in expanded_vrs):
                            padded = fitz.Rect(
                                bbox.x0 - pad,
                                bbox.y0 - pad,
                                bbox.x1 + pad,
                                bbox.y1 + pad,
                            )
                            char_bboxes.append(padded)
        return char_bboxes

    @classmethod
    def _erase_scan_image_pixels_keeping_line_art(cls, page, view_rects):
        """
        スキャン画像上のOCRテキストを編集した際、ベクターの表罫線（LINE_ART）は消さずに
        背景スキャン画像上の元文字ピクセルだけを白塗り消去して文字の重なりを防ぐ。
        """
        if not view_rects:
            return
        page_bound = page.rect
        for vr in view_rects:
            padded = fitz.Rect(vr.x0 - 1.2, vr.y0 - 1.0, vr.x1 + 1.2, vr.y1 + 1.0) & page_bound
            if not padded.is_empty:
                page.add_redact_annot(padded, fill=(1, 1, 1))

        img_pixels = getattr(fitz, "PDF_REDACT_IMAGE_PIXELS", 2)
        gfx_none = getattr(fitz, "PDF_REDACT_LINE_ART_NONE", 0)
        text_opt = getattr(fitz, "PDF_REDACT_TEXT_REMOVE", 0)
        try:
            page.apply_redactions(
                images=img_pixels,
                graphics=gfx_none,
                text=text_opt,
            )
        except TypeError:
            page.apply_redactions(images=img_pixels)

    @classmethod
    def apply_text_only_redactions_to_page(cls, page, raw_rects, keep_image_raw_rects=None):
        """テキストのみ墨消しをページへ適用する。

        raw_rects（通常群）は従来どおり、スキャン画像上の文字については
        画像側の字形ピクセルも消去する（可視の置換文字との二重表示防止）。
        keep_image_raw_rects（画像を残す群）は背景画像のピクセルに一切
        触れず、文字データだけを取り除く。OCR文字の不可視置換用で、
        見た目（画像）をそのままに内部の文字データだけを差し替える。
        """
        stroked_blocks = _capture_stroked_text_blocks(page)
        if raw_rects:
            view_rects = cls._raw_rects_to_view_rects(page, raw_rects)
            if view_rects:
                cls._erase_overlay_image_pixels_for_rects(page, view_rects)
                cls._remove_text_chars_in_view_rects(page, view_rects)

        if keep_image_raw_rects:
            keep_view_rects = cls._raw_rects_to_view_rects(page, keep_image_raw_rects)
            if keep_view_rects:
                cls._remove_text_chars_in_view_rects(page, keep_view_rects)

        _repair_stroked_text_widths(page, stroked_blocks)

    @classmethod
    def _erase_overlay_image_pixels_for_rects(cls, page, view_rects):
        # OCRマーカー色のテキスト、またはスキャン画像の上に乗ったテキスト領域は
        # ベクター罫線を維持したまま背景のスキャン文字ピクセルも白塗り消去して重なりを防ぐ。
        # 画像上のテキストは、文字レイヤー側を消しても画像側に同じ字形が焼き付いて
        # 残るため、置換後の文字と二重に表示されてしまう。字形が画像に残るかどうかは
        # 文字色とは無関係なので、色で対象を絞らず、画像と重なるスパンは一律に対象とする
        # （以前はマーカー色と黒系のレイヤーだけが対象で、それ以外の色のレイヤーでは
        # 画像の字形だけが消え残っていた）。
        try:
            from core.ocr_cleaner import OCR_TEXT_MARKER_SRGB_INTS
            ocr_pixel_erase_rects = []
            has_page_images = bool(page.get_images())
            raw_dict_check = page.get_text("rawdict")
            image_rects = []
            if has_page_images:
                for blk in raw_dict_check.get("blocks", []):
                    if blk.get("type") == 1:
                        image_rects.append(fitz.Rect(blk.get("bbox", (0, 0, 0, 0))))

            for blk in raw_dict_check.get("blocks", []):
                if blk.get("type") != 0:
                    continue
                for ln in blk.get("lines", []):
                    for sp in ln.get("spans", []):
                        sp_color = sp.get("color")
                        sp_rect = fitz.Rect(sp.get("bbox", (0, 0, 0, 0)))
                        is_ocr_marker = sp_color in OCR_TEXT_MARKER_SRGB_INTS
                        is_scan_overlay_text = (
                            has_page_images
                            and any(ir.intersects(sp_rect) for ir in image_rects)
                        )
                        if is_ocr_marker or is_scan_overlay_text:
                            for vr in view_rects:
                                if sp_rect.intersects(vr):
                                    ocr_pixel_erase_rects.append(vr)
                                    ocr_pixel_erase_rects.append(sp_rect)
            if ocr_pixel_erase_rects:
                cls._erase_scan_image_pixels_keeping_line_art(page, ocr_pixel_erase_rects)
        except Exception:
            logger.debug("Optional OCR pixel redaction check skipped", exc_info=True)

    @classmethod
    def _remove_text_chars_in_view_rects(cls, page, view_rects):
        """表示座標の矩形群について、文字データだけを取り除く（画像・線画は残す）。"""
        img_none = getattr(fitz, "PDF_REDACT_IMAGE_NONE", 0)
        gfx_none = getattr(fitz, "PDF_REDACT_LINE_ART_NONE", 0)
        text_opt = getattr(fitz, "PDF_REDACT_TEXT_REMOVE", 0)

        clip_bounds = [
            fitz.Rect(vr.x0 - 1.5, vr.y0 - 1.5, vr.x1 + 1.5, vr.y1 + 1.5)
            for vr in view_rects
        ]
        for pad in (0.1, 0.35, 0.75, 1.2):
            char_bboxes = cls._collect_surviving_char_bboxes(page, view_rects, pad=pad)
            if not char_bboxes:
                break

            for r in char_bboxes:
                clipped_r = r
                for cb in clip_bounds:
                    inter = r & cb
                    if not inter.is_empty:
                        clipped_r = inter
                        break
                page.add_redact_annot(clipped_r, fill=False)

            try:
                page.apply_redactions(
                    images=img_none,
                    graphics=gfx_none,
                    text=text_opt,
                )
            except TypeError:
                page.apply_redactions(images=img_none)

            if not cls._collect_surviving_char_bboxes(page, view_rects, pad=0.0):
                break

        for extra_pad in (0.0, 1.5, 3.5, 6.0):
            surviving = cls._collect_surviving_char_bboxes(page, view_rects, pad=extra_pad)
            if not surviving:
                break
            for r in surviving:
                page.add_redact_annot(r, fill=False)
            for vr in view_rects:
                exp_vr = fitz.Rect(vr.x0 - extra_pad, vr.y0 - extra_pad, vr.x1 + extra_pad, vr.y1 + extra_pad)
                page.add_redact_annot(exp_vr, fill=False)
            try:
                page.apply_redactions(
                    images=img_none,
                    graphics=gfx_none,
                    text=text_opt,
                )
            except TypeError:
                page.apply_redactions(images=img_none)

    @classmethod
    def _apply_redaction_view_rects_to_page(cls, page, view_rects, fill_color=(1, 1, 1)):
        if not view_rects:
            return

        stroked_blocks = _capture_stroked_text_blocks(page)
        for vr in view_rects:
            page.add_redact_annot(vr, fill=fill_color)

        for existing in list(page.annots() or []):
            if existing.type[0] == fitz.PDF_ANNOT_REDACT:
                continue
            if any(existing.rect.intersects(vr) for vr in view_rects):
                page.delete_annot(existing)

        for link in list(page.get_links() or []):
            link_rect = fitz.Rect(link.get("from", (0, 0, 0, 0)))
            if any(link_rect.intersects(vr) for vr in view_rects):
                try:
                    page.delete_link(link)
                except Exception:
                    logger.debug("Optional PDF operation skipped", exc_info=True)

        if hasattr(page, "widgets") and hasattr(page, "delete_widget"):
            for widget in list(page.widgets() or []):
                if any(widget.rect.intersects(vr) for vr in view_rects):
                    try:
                        page.delete_widget(widget)
                    except Exception:
                        logger.debug("Optional widget deletion skipped", exc_info=True)

        img_opt = getattr(fitz, "PDF_REDACT_IMAGE_PIXELS", 2)
        graphics_opt = getattr(
            fitz,
            "PDF_REDACT_LINE_ART_REMOVE_IF_COVERED",
            1,
        )
        text_opt = getattr(fitz, "PDF_REDACT_TEXT_REMOVE", 0)

        try:
            page.apply_redactions(
                images=img_opt,
                graphics=graphics_opt,
                text=text_opt,
            )
        except TypeError:
            try:
                page.apply_redactions(
                    images=img_opt,
                    graphics=graphics_opt,
                )
            except TypeError:
                page.apply_redactions(images=img_opt)

        img_none = getattr(fitz, "PDF_REDACT_IMAGE_NONE", 0)
        gfx_none = getattr(fitz, "PDF_REDACT_LINE_ART_NONE", 0)
        for pad in (0.5, 1.5, 2.5, 5.0, 10.0):
            surviving_bboxes = cls._collect_surviving_char_bboxes(
                page, view_rects, pad=pad, tol=0.0
            )
            if not surviving_bboxes:
                break
            for cb in surviving_bboxes:
                page.add_redact_annot(cb, fill=False)
            try:
                page.apply_redactions(
                    images=img_none,
                    graphics=gfx_none,
                    text=text_opt,
                )
            except TypeError:
                page.apply_redactions(images=img_none)

        _repair_stroked_text_widths(page, stroked_blocks)

    @classmethod
    def bake_annotations_to_doc(cls, doc, page_annotations, verify=True):
        for page_idx in range(len(doc)):
            page = doc[page_idx]
            ann_list = page_annotations.get(page_idx, [])

            saved_rot = page.rotation % 360
            saved_crop = get_effective_cropbox(page)
            cls._validate_annotations_for_bake(ann_list, page_idx)
            crop_outside_raw = get_crop_outside_rects(page.mediabox, saved_crop)

            try:
                cls._bake_page_annotations(
                    page, page_idx, ann_list, saved_rot, saved_crop, crop_outside_raw, verify
                )
            finally:
                try:
                    if page.rotation != saved_rot:
                        page.set_rotation(saved_rot)
                except Exception:
                    logger.debug("Failed to restore page rotation after bake", exc_info=True)
                try:
                    if saved_crop != page.mediabox:
                        page.set_cropbox(saved_crop)
                except Exception:
                    logger.debug("Failed to restore page cropbox after bake", exc_info=True)

    @staticmethod
    def _validate_annotations_for_bake(ann_list, page_idx):
        for pos, ann in enumerate(ann_list):
            if not isinstance(ann, dict):
                raise ValueError(
                    f"Page {page_idx + 1}: annotation #{pos} is not a dict: {type(ann).__name__}"
                )
            if "type" not in ann:
                raise ValueError(
                    f"Page {page_idx + 1}: annotation #{pos} is missing required 'type'"
                )
            ann_type = ann.get("type")
            if ann_type == "highlight":
                if "rect" not in ann:
                    raise ValueError(
                        f"Page {page_idx + 1}: highlight annotation #{pos} is missing required 'rect'"
                    )
                try:
                    fitz.Rect(ann["rect"])
                except Exception as exc:
                    raise ValueError(
                        f"Page {page_idx + 1}: highlight annotation #{pos} has invalid 'rect': {ann['rect']!r}"
                    ) from exc
            elif ann_type == "text":
                if "text" not in ann:
                    raise ValueError(
                        f"Page {page_idx + 1}: text annotation #{pos} is missing required 'text'"
                    )
                if "pos" not in ann:
                    raise ValueError(
                        f"Page {page_idx + 1}: text annotation #{pos} is missing required 'pos'"
                    )
                try:
                    fitz.Point(*ann["pos"])
                except Exception as exc:
                    raise ValueError(
                        f"Page {page_idx + 1}: text annotation #{pos} has invalid 'pos': {ann['pos']!r}"
                    ) from exc
            elif ann_type == "draw":
                if "points" not in ann:
                    raise ValueError(
                        f"Page {page_idx + 1}: draw annotation #{pos} is missing required 'points'"
                    )
            elif ann_type in ("box_erase", "text_redact"):
                if "rect" not in ann:
                    raise ValueError(
                        f"Page {page_idx + 1}: {ann_type} annotation #{pos} is missing required 'rect'"
                    )
                try:
                    fitz.Rect(ann["rect"])
                except Exception as exc:
                    raise ValueError(
                        f"Page {page_idx + 1}: {ann_type} annotation #{pos} has invalid 'rect': {ann['rect']!r}"
                    ) from exc
            elif ann_type == "erase":
                if "points" not in ann:
                    raise ValueError(
                        f"Page {page_idx + 1}: erase annotation #{pos} is missing required 'points'"
                    )

    @classmethod
    def _bake_page_annotations(cls, page, page_idx, ann_list, saved_rot, saved_crop, crop_outside_raw, verify):
        page.set_rotation(0)
        page.set_cropbox(page.mediabox)

        user_erase_raw = []
        for ann in ann_list:
            if ann["type"] in ("erase", "box_erase"):
                user_erase_raw.extend(annotation_to_erase_rects(ann))

        all_erase_raw = crop_outside_raw + user_erase_raw
        if all_erase_raw:
            all_erase_view = cls._raw_rects_to_view_rects(page, all_erase_raw)
            cls._apply_redaction_view_rects_to_page(
                page,
                all_erase_view,
                fill_color=(1, 1, 1),
            )
            if verify:
                cls._verify_page_redaction(page, page_idx, all_erase_view)

        text_only_redact_raw, keep_image_redact_raw = (
            split_text_only_redact_raw_rects(ann_list)
        )
        if text_only_redact_raw or keep_image_redact_raw:
            cls.apply_text_only_redactions_to_page(
                page, text_only_redact_raw, keep_image_redact_raw
            )
            if verify:
                text_only_view = cls._raw_rects_to_view_rects(
                    page, text_only_redact_raw + keep_image_redact_raw
                )
                cls._verify_page_text_only_redaction(page, page_idx, text_only_view)

        existing_font_names = {f[4] for f in (page.get_fonts() or []) if len(f) > 4}
        jp_font_alias = "jp_font"
        alias_idx = 1
        while jp_font_alias in existing_font_names:
            alias_idx += 1
            jp_font_alias = f"jp_font_{alias_idx}"

        for idx, ann in enumerate(ann_list):
            if ann["type"] == "text_redact":
                continue

            user_later_erases = get_later_user_erase_rects(ann_list, idx, ann)
            stroke_clip_erases = list(crop_outside_raw) + user_later_erases

            if ann["type"] in ("erase", "box_erase"):
                erase_rects = annotation_to_erase_rects(ann)
                shape = page.new_shape()
                has_erase_rect = False
                for er in erase_rects:
                    clipped_er = er & saved_crop
                    if not clipped_er.is_empty:
                        vr = raw_rect_to_view_rect(page, clipped_er)
                        shape.draw_rect(vr)
                        has_erase_rect = True
                if has_erase_rect:
                    shape.finish(color=None, fill=(1.0, 1.0, 1.0))
                    shape.commit()

            elif ann["type"] == "highlight":
                r = fitz.Rect(ann["rect"])
                r.normalize()
                r &= saved_crop
                if r.is_empty:
                    continue
                if is_rect_substantially_erased(r, user_later_erases):
                    continue
                vr = raw_rect_to_view_rect(page, r)
                hl_color = tuple(ann.get("color", (0.98, 0.90, 0.05)))
                hl_opacity = float(ann.get("opacity", HIGHLIGHT_OPACITY))
                shape = page.new_shape()
                shape.draw_rect(vr)
                shape.finish(
                    color=None,
                    fill=hl_color,
                    fill_opacity=hl_opacity,
                )
                shape.commit()

            elif ann["type"] == "draw":
                stroke_color = tuple(ann.get("color", DEFAULT_COLOR))
                stroke_width = float(ann.get("width", DRAW_WIDTH))
                segments = clip_stroke_by_rects(ann["points"], stroke_clip_erases)
                shape = page.new_shape()
                has_drawn = False
                for seg in segments:
                    view_points = [raw_pdf_to_view_point(page, fitz.Point(x, y)) for x, y in seg]
                    if len(view_points) >= 2:
                        p_first = view_points[0]
                        if all(math.hypot(p.x - p_first.x, p.y - p_first.y) < 1e-3 for p in view_points[1:]):
                            view_points = [p_first, fitz.Point(p_first.x + 0.01, p_first.y + 0.01)]
                        shape.draw_polyline(view_points)
                        has_drawn = True
                if has_drawn:
                    shape.finish(
                        color=stroke_color,
                        width=stroke_width,
                        lineCap=1,
                        lineJoin=1,
                    )
                    shape.commit()

            elif ann["type"] == "text":
                text_bbox = estimate_text_bbox_in_pdf(ann)
                if not saved_crop.intersects(text_bbox):
                    continue
                if is_rect_substantially_erased(text_bbox, user_later_erases):
                    continue

                fontsize = float(ann.get("fontsize", TEXT_FONT_SIZE))
                text_color = tuple(ann.get("color", (0.0, 0.0, 0.0)))
                ann_rot = int(ann.get("rotation", saved_rot)) % 360
                # invisible な注釈は、OCRレイヤーと同じく見えない文字
                # （レンダリングモード3）として挿入する。抽出・検索は可能。
                render_mode = 3 if ann.get("invisible") else 0

                raw_pt = fitz.Point(*ann["pos"])
                if "baseline_pos" in ann:
                    raw_base_pt = fitz.Point(*ann["baseline_pos"])
                else:
                    raw_base_pt = fitz.Point(raw_pt.x, raw_pt.y + fontsize * 0.88)

                v_down = raw_base_pt - raw_pt
                v_len = math.hypot(v_down.x, v_down.y)
                if v_len > 1e-3:
                    u_down = fitz.Point(v_down.x / v_len, v_down.y / v_len)
                else:
                    u_down = fitz.Point(0.0, 1.0)
                line_step_raw = u_down * (fontsize * TEXT_LINE_SPACING)

                lines = str(ann.get("text", "")).split("\n")
                for line_idx, line_str in enumerate(lines):
                    if not line_str:
                        continue
                    line_raw_base = raw_base_pt + line_step_raw * line_idx
                    view_pos = raw_pdf_to_view_point(page, line_raw_base)

                    inserted = False
                    if JAPANESE_FONT:
                        try:
                            page.insert_text(
                                view_pos,
                                line_str,
                                fontsize=fontsize,
                                color=text_color,
                                rotate=ann_rot,
                                render_mode=render_mode,
                                fontfile=JAPANESE_FONT,
                                fontname=jp_font_alias,
                            )
                            inserted = True
                        except Exception:
                            inserted = False

                    if not inserted:
                        page.insert_text(
                            view_pos,
                            line_str,
                            fontsize=fontsize,
                            color=text_color,
                            rotate=ann_rot,
                            render_mode=render_mode,
                            fontname="japan",
                        )

    @classmethod
    def extract_pages_as_doc(cls, doc, page_indices, page_annotations=None):
        """tobytes()を介さず、指定ページを直接 insert_pdf した新しい fitz.Document を返す"""
        with FITZ_LOCK:
            sub_doc = fitz.open()
            mapped_annots = {}

            for new_idx, old_idx in enumerate(page_indices):
                if 0 <= old_idx < len(doc):
                    sub_doc.insert_pdf(doc, from_page=old_idx, to_page=old_idx)
                    if page_annotations and old_idx in page_annotations and page_annotations[old_idx]:
                        mapped_annots[new_idx] = copy.deepcopy(page_annotations[old_idx])

            if mapped_annots:
                try:
                    cls.bake_annotations_to_doc(sub_doc, mapped_annots, verify=False)
                except Exception:
                    sub_doc.close()
                    raise

            return sub_doc

    @classmethod
    def extract_pages_as_bytes(cls, doc, page_indices, page_annotations=None):
        with FITZ_LOCK:
            sub_doc = cls.extract_pages_as_doc(doc, page_indices, page_annotations)
            try:
                return sub_doc.tobytes(garbage=2, deflate=True)
            finally:
                sub_doc.close()

    @classmethod
    def build_merged_two_pages_doc(cls, doc, first_idx, second_idx,
                                   orientation="horizontal",
                                   trim_first=0.0, trim_second=0.0,
                                   offset_second_x=0.0, offset_second_y=0.0):
        """2ページを左右または上下に並べた、1ページだけの新しい文書を返す。

        FAXで1枚の書類が2ページに分かれて届いた場合などに、2ページを
        1枚にくっつけるための合成処理。画像化はせず、show_pdf_page で
        元ページをそのまま貼るので、文字データや画質は保たれる。
        呼び出し側が返り値の文書を所有する（元文書は変更しない）。

        - orientation="horizontal": first を左、second を右に並べる。
          orientation="vertical": first を上、second を下に並べる。
        - trim_first / trim_second は各ページの「内側」から削る量（pt）。
          左右なら first の右端と second の左端、上下なら first の下端と
          second の上端を削る。はみ出し防止のため、各ページの内側の
          辺の長さから 20pt を残す範囲に丸める。
        - 回転付きページは remove_rotation() で回転を見た目どおり内容へ
          焼き込んでから貼るため、表示どおりの向きで結合される。
        - サイズの異なる2ページは、並べる方向と直交する軸で中央寄せする
          （左右なら縦方向、上下なら横方向）。
        - offset_second_x / offset_second_y は2枚目の位置の微調整（pt）。
          左右並びで上下の段差を直す、上下並びで左右のずれを直す、といった
          使い方を想定する。ずらした分はできあがりのページが広がって
          受け止めるため、端が切れることはない（重ねる方向にずらした
          場合は、その分ページが小さくなる）。
        """
        if orientation not in ("horizontal", "vertical"):
            raise ValueError(f"orientation が不正です: {orientation!r}")
        if first_idx == second_idx:
            raise ValueError("結合する2ページに同じページが指定されています")
        with FITZ_LOCK:
            for idx in (first_idx, second_idx):
                if not (0 <= idx < len(doc)):
                    raise ValueError(f"ページ番号が範囲外です: {idx}")

            # 回転・CropBox を正規化した作業用コピー（元文書は触らない）
            work = fitz.open()
            try:
                work.insert_pdf(doc, from_page=first_idx, to_page=first_idx)
                work.insert_pdf(doc, from_page=second_idx, to_page=second_idx)
                pages = [work[0], work[1]]
                for page in pages:
                    normalize_page_rotation(page)

                rects = [page.rect for page in pages]
                crops = [page.cropbox for page in pages]
                sizes = [(r.width, r.height) for r in rects]

                def _clamp_trim(trim, length):
                    return max(0.0, min(float(trim), max(0.0, length - 20.0)))

                # 2枚目の位置の微調整（±500pt に丸める）
                off_x = max(-500.0, min(500.0, float(offset_second_x or 0.0)))
                off_y = max(-500.0, min(500.0, float(offset_second_y or 0.0)))

                if orientation == "horizontal":
                    trim_a = _clamp_trim(trim_first, sizes[0][0])
                    trim_b = _clamp_trim(trim_second, sizes[1][0])
                    kept = [sizes[0][0] - trim_a, sizes[1][0] - trim_b]
                    base_h = max(sizes[0][1], sizes[1][1])
                    # clip はメディアボックス座標（cropbox 基準）で指定する
                    clips = [
                        fitz.Rect(crops[0].x0, crops[0].y0,
                                  crops[0].x1 - trim_a, crops[0].y1),
                        fitz.Rect(crops[1].x0 + trim_b, crops[1].y0,
                                  crops[1].x1, crops[1].y1),
                    ]
                    origins = [
                        (0.0, (base_h - sizes[0][1]) / 2),
                        (kept[0] + off_x, (base_h - sizes[1][1]) / 2 + off_y),
                    ]
                    dims = [(kept[0], sizes[0][1]), (kept[1], sizes[1][1])]
                else:
                    trim_a = _clamp_trim(trim_first, sizes[0][1])
                    trim_b = _clamp_trim(trim_second, sizes[1][1])
                    kept = [sizes[0][1] - trim_a, sizes[1][1] - trim_b]
                    base_w = max(sizes[0][0], sizes[1][0])
                    clips = [
                        fitz.Rect(crops[0].x0, crops[0].y0,
                                  crops[0].x1, crops[0].y1 - trim_a),
                        fitz.Rect(crops[1].x0, crops[1].y0 + trim_b,
                                  crops[1].x1, crops[1].y1),
                    ]
                    origins = [
                        ((base_w - sizes[0][0]) / 2, 0.0),
                        ((base_w - sizes[1][0]) / 2 + off_x, kept[0] + off_y),
                    ]
                    dims = [(sizes[0][0], kept[0]), (sizes[1][0], kept[1])]

                # ずらし分も含めた全体の外接範囲を新しいページにする
                min_x = min(o[0] for o in origins)
                min_y = min(o[1] for o in origins)
                max_x = max(o[0] + d[0] for o, d in zip(origins, dims))
                max_y = max(o[1] + d[1] for o, d in zip(origins, dims))
                new_w = max_x - min_x
                new_h = max_y - min_y
                targets = [
                    fitz.Rect(ox - min_x, oy - min_y,
                              ox - min_x + dw, oy - min_y + dh)
                    for (ox, oy), (dw, dh) in zip(origins, dims)
                ]

                merged = fitz.open()
                try:
                    page = merged.new_page(width=new_w, height=new_h)
                    for pos in (0, 1):
                        page.show_pdf_page(
                            targets[pos], work, pos,
                            clip=clips[pos], keep_proportion=False,
                        )
                except Exception:
                    merged.close()
                    raise
                return merged
            finally:
                work.close()

    @classmethod
    def _verify_page_text_only_redaction(cls, page, page_idx, view_rects):
        page_bound = page.rect
        clipped_rects = [vr & page_bound for vr in view_rects if not (vr & page_bound).is_empty]
        if not clipped_rects:
            return
        surviving = cls._collect_surviving_char_bboxes(page, clipped_rects, pad=0.0, tol=0.0)
        if surviving:
            raise RuntimeError(
                f"{page_idx + 1}ページ目の編集対象テキスト領域に元の文字データが残存しています。"
            )

    @classmethod
    def _verify_page_redaction(cls, page, page_idx, view_rects):
        page_bound = page.rect
        clipped_rects = [vr & page_bound for vr in view_rects if not (vr & page_bound).is_empty]
        if not clipped_rects:
            return

        surviving = cls._collect_surviving_char_bboxes(page, clipped_rects, pad=0.0, tol=0.0)
        if surviving:
            raise RuntimeError(
                f"{page_idx + 1}ページ目の墨消し領域内に文字データが残存しています。"
            )

        for link in page.get_links() or []:
            l_rect = fitz.Rect(link.get("from", (0, 0, 0, 0)))
            if any(l_rect.intersects(vr) for vr in clipped_rects):
                raise RuntimeError(
                    f"{page_idx + 1}ページ目の墨消し領域内にリンク情報が残存しています。"
                )

    @classmethod
    def _verify_saved_pdf(cls, temp_path, expected_pages):
        with FITZ_LOCK:
            verify_doc = fitz.open(temp_path)
            try:
                if len(verify_doc) != expected_pages:
                    raise RuntimeError("保存後のページ数が一致しません。")
                for page in verify_doc:
                    _ = page.rect
            finally:
                verify_doc.close()

    @staticmethod
    def _notify_shell_file_updated(filepath: str) -> None:
        if sys.platform != "win32":
            return
        try:
            import ctypes
            abs_path = os.path.abspath(filepath)
            ctypes.windll.shell32.SHChangeNotify(0x00002000, 0x1005, abs_path, None)
        except Exception:
            logger.debug("SHChangeNotify failed after save", exc_info=True)

    @staticmethod
    def _atomic_replace_preserving_acl(temp_path: str, target_path: str, backup_path: str) -> None:
        # 保存先が読み取り専用属性だと Windows の ReplaceFileW が失敗するため、
        # ユーザーが明示的に上書き保存を選んだ場合は属性を外してから置き換える。
        if sys.platform == "win32" and os.path.exists(target_path):
            try:
                os.chmod(target_path, 0o666)
            except Exception:
                logger.debug("Failed to clear read-only attribute before save", exc_info=True)
        if sys.platform == "win32" and os.path.exists(target_path):
            try:
                import ctypes
                replace_fn = ctypes.windll.kernel32.ReplaceFileW
                replace_fn.argtypes = [
                    ctypes.c_wchar_p,
                    ctypes.c_wchar_p,
                    ctypes.c_wchar_p,
                    ctypes.c_ulong,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                ]
                replace_fn.restype = ctypes.c_int
                res = replace_fn(
                    str(target_path),
                    str(temp_path),
                    str(backup_path),
                    0x00000001,
                    None,
                    None,
                )
                if res != 0:
                    return
            except Exception:
                logger.debug("ReplaceFileW fallback to os.replace", exc_info=True)

        if os.path.exists(target_path):
            if os.path.exists(backup_path):
                try:
                    os.remove(backup_path)
                except OSError:
                    pass
            os.replace(target_path, backup_path)
        os.replace(temp_path, target_path)

    @staticmethod
    def _is_encrypted_document(doc):
        try:
            if getattr(doc, "is_encrypted", False):
                return True
        except Exception:
            pass
        try:
            metadata = doc.metadata
            if metadata and metadata.get("encryption"):
                return True
        except Exception:
            pass
        return False

    @classmethod
    def save_safely(cls, source_doc, page_annotations, filepath, current_file, *, allow_strip_encryption=False):
        try:
            page_count = len(source_doc)
        except Exception:
            return source_doc, ValueError("Invalid source document")
        if page_count == 0:
            return source_doc, ValueError("0-page document cannot be saved")
        if not allow_strip_encryption and cls._is_encrypted_document(source_doc):
            return source_doc, ValueError(
                "Encrypted document cannot be saved without stripping encryption; "
                "pass allow_strip_encryption=True to strip it explicitly"
            )

        work_doc = None
        temp_path = None

        try:
            abs_filepath = os.path.abspath(filepath)
            dir_name = os.path.dirname(abs_filepath) or "."
            fd, temp_path = tempfile.mkstemp(suffix=".pdf", dir=dir_name)
            os.close(fd)

            with FITZ_LOCK:
                work_doc = fitz.open()
                work_doc.insert_pdf(source_doc)
                # しおり（TOC）は insert_pdf では引き継がれないため明示的に複製する。
                try:
                    toc = source_doc.get_toc()
                    if toc:
                        work_doc.set_toc(toc)
                except Exception:
                    logger.debug("Optional TOC copy skipped", exc_info=True)
                # 添付ファイルは insert_pdf では引き継がれないため明示的に複製する。
                # （Quick R1 指摘【5】：保存のたびに添付ファイルが消えていた。
                # PyMuPDF 公式ドキュメントにも insert_pdf は Embedded Files を
                # コピーしないと明記されている。）
                # 復元対象は保存時点で source_doc に残っているものに限る。
                # 墨消しで削除された添付は source_doc に無いため復活しない。
                try:
                    for _att_name in list(source_doc.embfile_names() or []):
                        try:
                            _att_data = source_doc.embfile_get(_att_name)
                            _att_info = source_doc.embfile_info(_att_name) or {}
                            _before = embedded_file_stream_xrefs(work_doc)
                            work_doc.embfile_add(
                                _att_name, _att_data,
                                desc=_att_info.get("description") or None)
                            # embfile_add には日付指定の引数がないため、
                            # 元の作成日・更新日を低レベルで書き戻す
                            # （Quick R1b 指摘【項目4】）。書き戻せない
                            # 場合は追加時点の日付になる（従来の挙動）。
                            _new = embedded_file_stream_xrefs(work_doc) - _before
                            if len(_new) == 1:
                                restore_embfile_dates(
                                    work_doc, _new.pop(), _att_info)
                        except Exception:
                            logger.debug("Attachment copy skipped: %s",
                                       _att_name, exc_info=True)
                except Exception:
                    logger.debug("Optional attachment copy skipped", exc_info=True)
                cls.bake_annotations_to_doc(work_doc, page_annotations, verify=True)

                try:
                    # insert_pdf では文書のメタデータは引き継がれないため、
                    # 元の文書（source_doc）のメタデータをベースに producer だけ更新する。
                    # set_metadata は渡した辞書で全項目を上書きするため、
                    # 受け付けるキーのみを抽出してタイトル・作成者などを保持する。
                    orig_meta = dict(source_doc.metadata or {})
                    producer_val = orig_meta.get("producer") or f"PyMuPDF {fitz.__doc__ or ''}".strip()
                    orig_meta["producer"] = producer_val
                    allowed_keys = ("title", "author", "subject", "keywords",
                                    "creator", "producer", "creationDate", "modDate")
                    clean_meta = {k: orig_meta[k] for k in allowed_keys if orig_meta.get(k)}
                    # 個人情報を含む項目は、個人情報の部分だけ取り除く
                    # （監査 U3：著者・件名の電話番号が残る問題）。
                    # 値全体が個人情報なら項目ごと落とし、それ以外は
                    # 個人情報でない部分（名前など）を残す。
                    # 選ばれなかった注釈は残るが、メタデータは保存時の
                    # 安全網としてここで掃除する。
                    try:
                        from core.accounting_tools import (
                            _iter_pii_matches,
                            _norm,
                            _remove_normalized_match,
                        )
                        for k, v in list(clean_meta.items()):
                            if k == "producer":
                                continue
                            cleaned = str(v)
                            for _kind, matched, _note in _iter_pii_matches(_norm(cleaned)):
                                cleaned = _remove_normalized_match(cleaned, matched)
                            if cleaned != str(v):
                                if cleaned.strip() == "":
                                    logger.debug("PII metadata removed on save: %s", k)
                                    del clean_meta[k]
                                else:
                                    logger.debug("PII in metadata removed on save: %s", k)
                                    clean_meta[k] = cleaned
                    except Exception:
                        logger.debug("Optional PII metadata check skipped", exc_info=True)
                    work_doc.set_metadata(clean_meta)
                except Exception:
                    logger.debug("Optional PDF operation skipped", exc_info=True)
                if hasattr(work_doc, "del_xml_metadata"):
                    try:
                        work_doc.del_xml_metadata()
                    except Exception:
                        logger.debug("Optional XML metadata deletion skipped", exc_info=True)
                if hasattr(work_doc, "subset_fonts"):
                    try:
                        work_doc.subset_fonts()
                    except Exception:
                        logger.debug("Optional font subsetting skipped", exc_info=True)

                work_doc.save(
                    temp_path,
                    garbage=4,
                    deflate=True,
                    clean=True,
                )
                work_doc.close()
                work_doc = None

                try:
                    with open(temp_path, "rb") as _fsync_f:
                        os.fsync(_fsync_f.fileno())
                except Exception:
                    logger.debug("fsync of temp file skipped", exc_info=True)

                cls._verify_saved_pdf(
                    temp_path,
                    expected_pages=len(source_doc),
                )

            backup_path = abs_filepath + ".bak-" + uuid.uuid4().hex[:12]
            try:
                cls._atomic_replace_preserving_acl(temp_path, abs_filepath, backup_path)
                temp_path = None
            except Exception as replace_err:
                if os.path.exists(backup_path) and not os.path.exists(abs_filepath):
                    try:
                        os.replace(backup_path, abs_filepath)
                    except Exception:
                        logger.debug("Failed to restore backup file", exc_info=True)
                return source_doc, replace_err

            if os.path.exists(backup_path):
                try:
                    os.remove(backup_path)
                except OSError:
                    pass

            cls._notify_shell_file_updated(abs_filepath)
            return source_doc, None

        finally:
            if work_doc is not None:
                work_doc.close()
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
