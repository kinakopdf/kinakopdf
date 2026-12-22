# -*- coding: utf-8 -*-
"""OCRモデル不足時のダウンロード前確認（監査 B-2）。

OCRダイアログの「実行」・「テスト実行」ボタンと、メイン画面の
範囲OCRで共通の確認経路。モデルが不足している場合、国会図書館の
サーバーから約151MBのダウンロードが始まる前に、通信先とサイズを
伝えて確認する。断られたら処理を始めない。

Yes/No の標準ボタンだけを使うため、承認の判定は
``answer == QMessageBox.StandardButton.Yes`` だけで済み、カスタム
ボタンを使った場合の exec() 戻り値の罠（Accepted が返らない）が
構造上起きない。

【fail-closed】不足の有無が分からない場合（読み込み失敗・判定中の
例外）は False を返して止める。分からないまま進むと、確認なしで
約151MBのダウンロードが始まるおそれがあるため。
"""
from PyQt6.QtWidgets import QMessageBox


def confirm_model_download(parent) -> bool:
    """OCRモデルが不足している場合、ダウンロード前に確認する。

    戻り値: 処理を続けてよいか。モデルが揃っている場合や、
    ndlocr-lite が入っていない場合（ダウンロード自体が発生しない）は
    True。不足の有無が分からない場合は False（止める）。
    """
    try:
        from core.ndl_ocr import MODEL_APPROX_SIZE_MB
        from core.ocr_engine import engine_ready, missing_model_info
    except Exception:
        # 不足の有無が分からないまま進むと、確認なしで約151MBの
        # ダウンロードが始まるおそれがある。分からない場合は止める。
        return False
    try:
        if engine_ready():
            return True
        info = missing_model_info()
    except Exception:
        # 判定中に例外が出た場合も同じく止める（fail-closed）。
        return False
    if info is None:
        # 不足なし。または ndlocr-lite 自体がなく、ダウンロード自体が
        # 発生しない（エンジン読み込み時のエラー表示に任せる）。
        return True
    # ファイル名ごとの概算サイズを表示する（ローカル実装の表示を採用）。
    try:
        from model_download import MODELS as _MODELS

        _key_by_filename = {
            filename: key for key, (filename, _h) in _MODELS.items()
        }
    except Exception:
        _key_by_filename = {}
    lines = []
    for name in info["files"]:
        key = _key_by_filename.get(name)
        size_mb = MODEL_APPROX_SIZE_MB.get(key) if key else None
        if size_mb:
            lines.append(f"・{name}（約{size_mb}MB）")
        else:
            lines.append(f"・{name}")
    files_text = "\n".join(lines)
    answer = QMessageBox.question(
        parent, "OCRモデルのダウンロード",
        "OCRに必要なモデルがこのPCにありません。\n"
        "国会図書館のサーバーからダウンロードします。\n\n"
        f"ダウンロード元: {info['url']}\n"
        f"{files_text}\n"
        f"合計 約{info['total_mb']}MB\n\n"
        "ダウンロード中は「中止」を押しても、ダウンロード中のモデル1件分の"
        "通信はすぐには止まりません（次のモデルからは止まります）。"
        "読み取る画像が外部に送られることはありません。"
        "終われば次回から確認なしで使えます。\n"
        "ダウンロードしますか？",
        QMessageBox.StandardButton.Yes
        | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes
