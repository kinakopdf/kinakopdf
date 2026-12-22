# -*- coding: utf-8 -*-
"""OCRモデル不足時のダウンロード前確認（監査 B-2）。

OCRダイアログの「実行」・「テスト実行」ボタンと、メイン画面の
範囲OCRで共通の確認経路。モデルが不足している場合、国会図書館の
サーバーから約151MBのダウンロードが始まる前に、通信先とサイズを
伝えて確認する。断られたら処理を始めない。
"""
from PyQt6.QtWidgets import QMessageBox


def confirm_model_download(parent) -> bool:
    """OCRモデルが不足している場合、ダウンロード前に確認する。

    戻り値: 処理を続けてよいか。モデルが揃っている場合や、
    ndlocr-lite が入っていない場合は True（後者はエンジン読み込み
    時のエラー表示に任せる）。
    """
    try:
        from core.ocr_engine import engine_ready, missing_model_info
    except Exception:
        return True
    try:
        if engine_ready():
            return True
        info = missing_model_info()
    except Exception:
        return True
    if info is None:
        return True
    files_text = "\n".join(f"・{name}" for name in info["files"])
    answer = QMessageBox.question(
        parent, "OCRモデルのダウンロード",
        "OCRに必要なモデルがこのPCにありません。\n"
        "国会図書館のサーバーからダウンロードします。\n\n"
        f"ダウンロード元: {info['url']}\n"
        f"{files_text}\n"
        f"合計 約{info['total_mb']}MB\n\n"
        "ダウンロード中は「中止」で処理を止められますが、"
        "ダウンロード自体は裏で続くことがあります。"
        "終われば次回から確認なしで使えます。\n"
        "ダウンロードしますか？",
        QMessageBox.StandardButton.Yes
        | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes
