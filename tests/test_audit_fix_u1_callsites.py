# -*- coding: utf-8 -*-
"""監査 U1a A-5（再監査 R2）: normalize_page_rotation の呼び出し側の洗い出し。

Quick は呼び出し側を「5か所・うち検証済み3か所・残り2か所」と
数えたが、実際の製品コードの呼び出しは 6か所ある。
R2再送のパックに含まれていたのは core/deskew.py:284 の1か所
だけで、残る5か所はパック外でQuickが実装コードを直接確認
できなかった。R2c では残る5か所
（core/receipt_split.py:661・739、core/pdf_engine.py:921、
ui/deskew_dialog.py:71、ui/perspective_dialog.py:63）を
実コードで確認し、いずれも平行移動ステップの失敗による
RuntimeError が握りつぶされずに呼び出し側へ伝わることを
このファイルのテストで確認する。いずれも UI 側で
QMessageBox まで届く（page_manager.py の各ハンドラと
receipt_split_dialog.py で except Exception -> QMessageBox）。

このファイルでは例外の伝播だけを検証する。メッセージ表示そのものは
page_manager 側の責務で、ここでは扱わない。
"""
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


_APP = None


def _ensure_app():
    # 戻り値をモジュール変数に保持する。呼び出し側で捨てると
    # QApplication が GC で消え、QWidget 生成時に Qt が abort する
    # （R2c で deskew/perspective の2テストが Abort した原因）。
    global _APP
    from PyQt6.QtWidgets import QApplication

    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


def _make_rotated_crop_doc(pages=1):
    """回転＋CropBox窓のあるページを持つ文書。

    CropBox (100,200)-(400,500)、Rotate 270。
    ずれ量 s = (200+500)-(0+842.4) = -142.4 != 0 のため、
    normalize_page_rotation は最後に内容を平行移動する。
    tests/test_audit_fix_u1.py と同じ作り方。
    """
    doc = fitz.open()
    for _ in range(pages):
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


def _failing_insert_contents(orig):
    """remove_rotation() の呼び出し（1回目）は通し、
    平行移動ステップ（2回目）だけ失敗させる。
    tests/test_audit_fix_u1.py と同じ仕組み。
    """
    calls = {"n": 0}

    def wrapper(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("insert_contents boom")
        return orig(*args, **kwargs)

    return wrapper


class TestNormalizeCallsitesPropagate(unittest.TestCase):
    """未検証だった3か所＋検証済み経路の回帰。"""

    def test_build_merged_two_pages_doc_propagates(self):
        """pdf_engine.py:921（2ページ結合）: 失敗が伝わる。"""
        import pymupdf

        from core.pdf_engine import PDFDocumentManager

        doc = _make_rotated_crop_doc(pages=2)
        try:
            orig = pymupdf.TOOLS._insert_contents
            with mock.patch.object(
                    pymupdf.TOOLS, "_insert_contents",
                    _failing_insert_contents(orig)):
                with self.assertRaises(RuntimeError) as cm:
                    PDFDocumentManager.build_merged_two_pages_doc(
                        doc, 0, 1)
            self.assertIn("平行移動", str(cm.exception))
        finally:
            doc.close()

    def test_deskew_dialog_init_propagates(self):
        """ui/deskew_dialog.py:71（傾き補正ダイアログの生成）:
        失敗がコンストラクタから伝わる。
        呼び出し側（page_manager.deskew_selected_pages）は
        QMessageBox.critical「傾きの検出に失敗しました」で表示する。
        """
        import pymupdf

        from ui.deskew_dialog import DeskewDialog

        _ensure_app()
        doc = _make_rotated_crop_doc(pages=1)
        try:
            orig = pymupdf.TOOLS._insert_contents
            with mock.patch.object(
                    pymupdf.TOOLS, "_insert_contents",
                    _failing_insert_contents(orig)):
                with self.assertRaises(RuntimeError) as cm:
                    DeskewDialog(None, doc, [0])
            self.assertIn("平行移動", str(cm.exception))
        finally:
            doc.close()

    def test_perspective_dialog_init_propagates(self):
        """ui/perspective_dialog.py:63（台形補正ダイアログの生成）:
        失敗がコンストラクタから伝わる。
        呼び出し側（page_manager.perspective_correct_page）は
        QMessageBox.critical「プレビューの準備に失敗しました」で表示する。
        """
        import pymupdf

        from ui.perspective_dialog import PerspectiveCorrectionDialog

        _ensure_app()
        doc = _make_rotated_crop_doc(pages=1)
        try:
            orig = pymupdf.TOOLS._insert_contents
            with mock.patch.object(
                    pymupdf.TOOLS, "_insert_contents",
                    _failing_insert_contents(orig)):
                with self.assertRaises(RuntimeError) as cm:
                    PerspectiveCorrectionDialog(None, doc, 0)
            self.assertIn("平行移動", str(cm.exception))
        finally:
            doc.close()

    def test_build_deskewed_pages_doc_propagates(self):
        """core/deskew.py:257（傾き補正の文書生成）: 失敗が伝わる。
        Quick 検証済み経路の回帰テスト。
        """
        import pymupdf

        from core.deskew import build_deskewed_pages_doc

        doc = _make_rotated_crop_doc(pages=1)
        try:
            orig = pymupdf.TOOLS._insert_contents
            with mock.patch.object(
                    pymupdf.TOOLS, "_insert_contents",
                    _failing_insert_contents(orig)):
                with self.assertRaises(RuntimeError) as cm:
                    build_deskewed_pages_doc(doc, [0], [0.0])
            self.assertIn("平行移動", str(cm.exception))
        finally:
            doc.close()

    def test_render_full_page_image_propagates(self):
        """core/receipt_split.py:661（レシート分割の全ページ画像化）:
        失敗が伝わる。Quick 検証済み経路の回帰テスト。
        """
        import pymupdf

        from core.receipt_split import render_full_page_image

        doc = _make_rotated_crop_doc(pages=1)
        try:
            orig = pymupdf.TOOLS._insert_contents
            with mock.patch.object(
                    pymupdf.TOOLS, "_insert_contents",
                    _failing_insert_contents(orig)):
                with self.assertRaises(RuntimeError) as cm:
                    render_full_page_image(doc, 0)
            self.assertIn("平行移動", str(cm.exception))
        finally:
            doc.close()

    def test_analyze_document_propagates(self):
        """core/receipt_split.py:739（レシート分割の解析）:
        失敗が伝わる。R2c で追加検証した箇所。
        呼び出し側（receipt_split_dialog._analyze）は
        QMessageBox.critical「解析エラー」で表示する。
        """
        import pymupdf

        from core.receipt_split import analyze_document

        doc = _make_rotated_crop_doc(pages=1)
        try:
            orig = pymupdf.TOOLS._insert_contents
            with mock.patch.object(
                    pymupdf.TOOLS, "_insert_contents",
                    _failing_insert_contents(orig)):
                with self.assertRaises(RuntimeError) as cm:
                    analyze_document(doc)
            self.assertIn("平行移動", str(cm.exception))
        finally:
            doc.close()


if __name__ == "__main__":
    unittest.main()
