# -*- coding: utf-8 -*-
"""国会図書館 NDLOCR-Lite を使うOCRエンジン（OCR強化版専用）。

Windows標準OCR（core/ocr_cleaner.py）と同じ chunk 形式
{"text": str, "bbox": (x0, y0, x1, y1)}（画像ピクセル座標）を返すので、
呼び出し側はエンジンの違いを意識しなくてよい。

モデル（ONNXファイル）は、exe同梱 → ローカルキャッシュ →
国会図書館のサーバーから取得（SHA-256検証つき）の順で解決する。
初回だけモデル取得で時間がかかることがある。推論はすべてこのPCの中で行い、
読み取り対象の画像が外部に送られることはない。
"""
import os
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PyQt6.QtGui import QImage

from core import logger
from core.ocr_cleaner import (
    _group_words_into_visual_rows,
    _merge_ocr_line_words_into_chunks,
    _normalize_numeric_ocr_misreads,
    normalize_strict_numeric_text,
)

_ENGINE_LOCK = threading.Lock()
_CALL_LOCK = threading.Lock()
_ENGINE: Optional[Tuple[Any, Any, Any, Any]] = None
_GLOBAL_CANCEL = threading.Event()

# モデルのダウンロード元（NDLOCR-Lite の model_download と同じ）。
MODEL_DOWNLOAD_BASE_URL = "https://lab.ndl.go.jp/dataset/ndlocr-lite/onnx/v2/"
# モデル1本あたりの概算サイズ（MB）。監査時の実測は合計約151MB
# （deim 約39MB、parseq 3本で約36・37・41MB）。確認ダイアログの
# 表示用の概算で、正確なバイト数ではない。
MODEL_APPROX_SIZE_MB = {
    "det_weights": 39,
    "rec_weights30": 36,
    "rec_weights50": 37,
    "rec_weights": 41,
}


class EngineLoadCancelled(RuntimeError):
    """OCRエンジンの準備（モデル取得・読み込み）を中止したこと。"""


class ModelDownloadConfirmationRequired(RuntimeError):
    """モデル取得の確認が済んでいないのにダウンロードが必要になった。

    呼び出し側は ui.ocr_model_confirm.confirm_model_download() で
    ユーザーの承認を取ってから download_confirmed=True で呼び直すこと。
    これが、確認をし忘れた呼び出し経路に対する安全網になる
    （承認なしに約151MBのダウンロードが始まるのを防ぐ）。
    """

    def __init__(self, info: Optional[Dict[str, Any]] = None):
        self.info = info
        files = (info or {}).get("files") or []
        self.missing = list(files)
        if info is not None:
            super().__init__(
                "OCR用モデルのダウンロードが確認されていません。"
                f"国会図書館のサーバーから約{info.get('total_mb', '?')}MBの"
                "モデルを取得します。ダウンロードする場合は確認ダイアログで"
                "承認してください。"
            )
        else:
            super().__init__(
                "OCR用モデルの不足状況が確認できなかったため、"
                "ダウンロードを行いません。"
            )


def _prepare_model_cache_dir() -> None:
    """キャッシュ置き場をあらかじめ作り、他人から読めない権限にしておく。

    ライブラリ側は cache.mkdir(parents=True, exist_ok=True) で作るだけで
    権限を指定しないため、呼び出し側で先に 0o700 で作る（監査 U2b 低1）。
    すでに存在する場合は権限だけ 0o700 にそろえる。作れなくても
    ライブラリ側が作り直すので、失敗は無視して続ける。
    Windows では Unix 権限の意味がないため何もしない。
    """
    if os.name == "nt":
        return
    try:
        from model_download import model_cache_dir

        cache = model_cache_dir()
        cache.mkdir(parents=True, exist_ok=True)
        os.chmod(cache, 0o700)
    except Exception:
        pass


# エンジン読み込み用の別スレッドと、その失敗内容。_ensure_engine が
# 読み込みを別スレッドで行い、待つ間はキャンセルを確認できるようにする。
_LOAD_THREAD_LOCK = threading.Lock()
_load_thread: Optional[threading.Thread] = None
_load_error: Optional[BaseException] = None


def engine_ready() -> bool:
    """エンジン（モデル読み込み済み）かどうか。"""
    return _ENGINE is not None


def request_shutdown_and_wait(timeout: float = 10.0) -> None:
    """ウインドウを閉じるとき用：実行中の推論を止め、終わるのを少し待つ。

    複数ウインドウのうち1つを閉じただけの場合に備え、待ち終わったら
    キャンセル合図は解除する（残ったウインドウのOCRが止まったままに
    ならないように）。
    """
    _GLOBAL_CANCEL.set()
    try:
        acquired = _CALL_LOCK.acquire(timeout=timeout)
        if acquired:
            _CALL_LOCK.release()
    finally:
        _GLOBAL_CANCEL.clear()


def _ndl_base_dir() -> Path:
    """NDLOCR-Lite の同梱 config/model の基準フォルダ。

    exe化（PyInstaller onefile）されている場合は _MEIPASS を基準にする
    （モジュールの __file__ は圧縮アーカイブ内の仮のパスになるため）。
    """
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
    import ocr as ndl_pipeline

    return Path(ndl_pipeline.__file__).resolve().parent


def _sha256_file(path) -> str:
    """ファイルの SHA-256 ハッシュ値を返す。"""
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def missing_model_info() -> Optional[Dict[str, Any]]:
    """不足しているOCRモデルの情報を返す。不足がなければ None。

    戻り値: {"files": [ファイル名...], "total_mb": 概算合計MB,
             "url": ダウンロード元のベースURL}。
    ダウンロード自体は行わない（確認ダイアログの表示用）。
    同梱・キャッシュの有無とハッシュは、NDLOCR-Lite の
    model_download.get_model_path と同じ基準で調べる。

    model_download が読み込めない場合（NDLOCR-Lite 自体が入って
    いない場合）は None を返す。ライブラリがなければダウンロード
    自体が発生しないため、呼び出し側は後続のエンジン読み込みで
    エラーになる（確認ダイアログは出さない）。
    逆に model_download が読めたのに基準フォルダ（_ndl_base_dir）
    が分からない場合は例外を送出する。ライブラリがある以上は
    ダウンロードが起きうるため、不足の有無が分からないまま
    「不足なし」として進ませない（fail-closed。呼び出し側の
    _ensure_engine / confirm_model_download が止める）。
    監査 R2 B-2：以前は _ndl_base_dir() の失敗も握りつぶして
    None を返していたため、_ensure_engine の外側の except
    （分からない場合は止める）が実質発火しなかった。
    """
    try:
        from model_download import MODELS, model_cache_dir
    except Exception:
        return None
    base = _ndl_base_dir()
    bundled_dir = base / "model"
    cache_dir = model_cache_dir()
    missing: List[str] = []
    total_mb = 0
    for key, (filename, expected_hash) in MODELS.items():
        if (bundled_dir / filename).is_file():
            continue
        cached = cache_dir / filename
        if cached.is_file():
            try:
                if _sha256_file(cached) == expected_hash:
                    continue
            except OSError:
                pass
        missing.append(filename)
        total_mb += MODEL_APPROX_SIZE_MB.get(key, 0)
    if not missing:
        return None
    return {"files": missing, "total_mb": total_mb,
            "url": MODEL_DOWNLOAD_BASE_URL}


def _resolve_model_path(filename: str, expected_hash: str) -> str:
    from model_download import get_model_path

    return str(get_model_path(filename, expected_hash, _ndl_base_dir() / "model"))


def _cancelled(cancel_event: Optional[threading.Event]) -> bool:
    """キャンセル合図（全体またはこの処理分）が出ているか。"""
    return _GLOBAL_CANCEL.is_set() or (
        cancel_event is not None and cancel_event.is_set())


def _load_engine_sync(
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[Any, Any, Any, Any]:
    """検出器と認識器を読み込む本体（初回だけモデル取得と読み込みで時間がかかる）。

    _ensure_engine から別スレッドで呼ぶ。モデルが欠けている場合は
    model_download.get_model_path が国会図書館のサーバーから
    ダウンロードする（確認ダイアログは呼び出し側＝ダイアログが
    _ensure_engine の前に出す。承認なしの取得は _ensure_engine の
    安全網で止める）。

    cancel_event が立ったら、モデル1件の取得が終わるたびに確認して
    次の取得へ進まず EngineLoadCancelled を出す。取得中の1件分の
    通信はライブラリ側に中断の仕組みがなく止められない。
    """
    global _ENGINE
    if _ENGINE is not None:
        return _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is not None:
            return _ENGINE
        if _cancelled(cancel_event):
            raise EngineLoadCancelled("OCRエンジンの準備を中止しました。")
        try:
            import ocr as ndl
            from model_download import MODELS
        except Exception as exc:
            raise RuntimeError(
                "NDLOCR-Lite（国会図書館のOCR）を読み込めませんでした。"
            ) from exc

        base = _ndl_base_dir()
        paths: Dict[str, str] = {}
        try:
            for key, (filename, expected_hash) in MODELS.items():
                if _cancelled(cancel_event):
                    raise EngineLoadCancelled(
                        "OCRエンジンの準備を中止しました。")
                paths[key] = _resolve_model_path(filename, expected_hash)
        except EngineLoadCancelled:
            raise
        except Exception as exc:
            raise RuntimeError(
                "OCR用モデルの取得に失敗しました。"
                "初回は国会図書館のサーバーからモデルをダウンロードするため、"
                "インターネット接続が必要です。"
            ) from exc

        if _cancelled(cancel_event):
            raise EngineLoadCancelled("OCRエンジンの準備を中止しました。")

        args = SimpleNamespace(
            det_weights=paths["det_weights"],
            det_classes=str(base / "config" / "ndl.yaml"),
            det_score_threshold=0.2,
            det_conf_threshold=0.25,
            det_iou_threshold=0.2,
            det_overlap_threshold=0.9,
            rec_weights=paths["rec_weights"],
            rec_weights30=paths["rec_weights30"],
            rec_weights50=paths["rec_weights50"],
            rec_classes=str(base / "config" / "NDLmoji.yaml"),
            device="cpu",
            enable_tcy=False,
            simple_mode=False,
        )
        logger.info("Loading NDLOCR-Lite models...")
        try:
            detector = ndl.get_detector(args)
            recognizer100 = ndl.get_recognizer(args=args)
            recognizer30 = ndl.get_recognizer(args=args, weights_path=args.rec_weights30)
            recognizer50 = ndl.get_recognizer(args=args, weights_path=args.rec_weights50)
        except Exception as exc:
            raise RuntimeError(
                "NDLOCR-Lite（国会図書館のOCR）の読み込みに失敗しました。"
            ) from exc
        _ENGINE = (detector, recognizer30, recognizer50, recognizer100)
        logger.info("NDLOCR-Lite models loaded.")
        return _ENGINE


def _load_engine_in_background(
    cancel_event: Optional[threading.Event] = None,
) -> None:
    """_load_engine_sync を別スレッドで実行し、失敗内容を保持する。"""
    global _load_error
    try:
        _load_engine_sync(cancel_event)
    except BaseException as exc:  # noqa: BLE001 - 呼び出し側へ渡すため保持する
        _load_error = exc


def _ensure_engine(
    cancel_event: Optional[threading.Event] = None,
    download_confirmed: bool = False,
) -> Tuple[Any, Any, Any, Any]:
    """検出器と認識器を読み込む（初回だけモデル取得と読み込みで時間がかかる）。

    読み込みは別スレッドで行い、待つ間は cancel_event を確認する。
    中止された場合は EngineLoadCancelled を送出する（監査 B-2：
    以前は _ensure_engine が cancel_event を取らず、ダウンロード中の
    中止ができなかった）。読み込みスレッド側もモデル1件ごとに
    キャンセルを確認するため、中止したあと次のモデルの取得には進まない。
    取得中の1件分の通信は裏で最後まで続くことがある
    （model_download のダウンロードループは中断できないため）。
    裏で終われば、次回はモデルが揃った状態で始まる。

    download_confirmed=True の場合だけモデル取得（ダウンロード）を
    行う。承認なしに取得が必要な場合は ModelDownloadConfirmationRequired
    を出す（確認をし忘れた呼び出し経路に対する安全網）。
    """
    global _load_thread, _load_error
    if _ENGINE is not None:
        return _ENGINE
    if _cancelled(cancel_event):
        raise EngineLoadCancelled("OCRエンジンの準備を中止しました。")
    with _LOAD_THREAD_LOCK:
        if _load_thread is None or not _load_thread.is_alive():
            # 安全網：ダウンロードが必要なのに承認が済んでいなければ止める。
            try:
                missing = missing_model_info()
            except Exception:
                # 不足の有無が分からないまま進むと、確認なしで約151MBの
                # ダウンロードが始まるおそれがある。分からない場合は止める。
                # missing_model_info() は、model_download 自体が読めない
                # 場合だけ None を返す（ライブラリがなければダウンロード
                # 自体が発生せず、後続のエンジン読み込みがエラーになる）。
                # 基準フォルダやキャッシュの判定に失敗した場合は例外に
                # なるので、ここで ModelDownloadConfirmationRequired
                # として止められる（監査 R2 B-2）。
                raise ModelDownloadConfirmationRequired(None)
            if missing is not None and not download_confirmed:
                raise ModelDownloadConfirmationRequired(missing)
            if missing is not None:
                _prepare_model_cache_dir()
            _load_error = None
            _load_thread = threading.Thread(
                target=_load_engine_in_background,
                args=(cancel_event,), daemon=True,
                name="ndl-ocr-engine-load")
            _load_thread.start()
        thread = _load_thread
    while thread.is_alive():
        thread.join(timeout=0.1)
        if _cancelled(cancel_event):
            raise EngineLoadCancelled("OCRエンジンの準備を中止しました。")
    if _load_error is not None:
        raise _load_error
    if _ENGINE is None:
        raise RuntimeError("OCRエンジンの読み込みに失敗しました。")
    return _ENGINE


def _qimage_to_rgb_array(qimg: QImage):
    """QImage を NDLOCR-Lite が受け取る RGB の numpy 配列に変換する。"""
    import numpy as np

    img = qimg.convertToFormat(QImage.Format.Format_RGB888)
    w, h = img.width(), img.height()
    bytes_per_line = img.bytesPerLine()
    ptr = img.bits()
    ptr.setsize(img.sizeInBytes())
    flat = np.frombuffer(bytes(ptr), dtype=np.uint8).reshape((h, bytes_per_line))
    return np.ascontiguousarray(flat[:, : w * 3].reshape((h, w, 3)))


def _lines_to_chunks(
    lines: Sequence[Dict[str, Any]], fix_numeric: bool, numeric_only: bool
) -> List[Dict[str, Any]]:
    """NDLOCR-Lite の行結果を、Windows標準OCRと同じ chunk 形式へ変換する。

    横書きの行は「単語」として扱い、既存の行グループ化・結合（数字の誤読補正
    を含む）をそのまま使う。縦書きの行は横書きの行と混ぜると並びが崩れるため、
    1行を1つの chunk としてそのまま返す。
    """
    words: List[Dict[str, Any]] = []
    vertical_chunks: List[Dict[str, Any]] = []
    for line in lines:
        text = str(line.get("text") or "").strip()
        if not text:
            continue
        box = line.get("boundingBox") or []
        try:
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
        except Exception:
            continue
        if not xs or not ys:
            continue
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        vertical_value = line.get("isVertical")
        if vertical_value is True or str(vertical_value).strip().lower() == "true":
            if numeric_only:
                text = normalize_strict_numeric_text(text, allow_standalone_dot=True)
            elif fix_numeric:
                text = _normalize_numeric_ocr_misreads(text)
            if text:
                vertical_chunks.append(
                    {"text": text, "bbox": (x0, y0, x1, y1), "vertical": True}
                )
        else:
            words.append(
                {"t": text, "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}
            )

    chunks: List[Dict[str, Any]] = []
    for row_words in _group_words_into_visual_rows(words):
        chunks.extend(
            _merge_ocr_line_words_into_chunks(
                row_words, fix_numeric=fix_numeric, numeric_only=numeric_only
            )
        )
    chunks.extend(vertical_chunks)
    return chunks


def run_ndl_ocr_batch_on_qimages(
    qimages: Sequence[QImage],
    fix_numeric: bool = True,
    cancel_event: Optional[threading.Event] = None,
    progress_callback: Optional[Callable[[int], None]] = None,
    numeric_only: bool = False,
    download_confirmed: bool = False,
) -> List[List[Dict[str, Any]]]:
    """複数ページ分の画像を NDLOCR-Lite で読み取り、ページごとの chunk 一覧を返す。

    呼び出し形式は run_windows_ocr_batch_on_qimages とそろえてある。
    キャンセルはページ単位で受け付ける（1ページの推論が終わるまでは待つ）。
    エンジン準備（初回のモデル取得・読み込み）中の中止も受け付ける。
    その場合は空リストを返し、取得中の1件分のダウンロードだけ裏で続く
    ことがある（次のモデルからは止まる）。
    モデル取得（ダウンロード）は download_confirmed=True の場合だけ行う。
    承認なしに取得が必要な場合は ModelDownloadConfirmationRequired が出る。
    """
    if not qimages or _GLOBAL_CANCEL.is_set() or (
        cancel_event is not None and cancel_event.is_set()
    ):
        return []

    for idx, qimg in enumerate(qimages):
        if qimg.isNull() or qimg.width() <= 0 or qimg.height() <= 0:
            raise RuntimeError(f"{idx + 1}ページ目のOCR用画像が空です。")

    detector, recognizer30, recognizer50, recognizer100 = None, None, None, None
    try:
        detector, recognizer30, recognizer50, recognizer100 = _ensure_engine(
            cancel_event=cancel_event, download_confirmed=download_confirmed)
    except EngineLoadCancelled:
        # エンジン準備中の中止。取得中の1件分のダウンロードだけ裏で続く
        # ことがある（次のモデルからは止まる）。
        return []

    import ocr as ndl

    temp_dir = tempfile.mkdtemp(prefix="secure_pdf_ocr_")
    results: List[List[Dict[str, Any]]] = []
    try:
        for idx, qimg in enumerate(qimages):
            if _GLOBAL_CANCEL.is_set() or (
                cancel_event is not None and cancel_event.is_set()
            ):
                return []
            img = _qimage_to_rgb_array(qimg)
            with _CALL_LOCK:
                result = ndl._run_ocr_on_image_array(
                    detector,
                    recognizer30,
                    recognizer50,
                    recognizer100,
                    f"page_{idx + 1}",
                    img,
                    temp_dir,
                    save_viz=False,
                )
            results.append(
                _lines_to_chunks(
                    result.get("json_lines") or [],
                    fix_numeric=fix_numeric,
                    numeric_only=numeric_only,
                )
            )
            if progress_callback is not None:
                try:
                    progress_callback(idx)
                except Exception:
                    pass
    finally:
        try:
            for name in os.listdir(temp_dir):
                try:
                    os.remove(os.path.join(temp_dir, name))
                except OSError:
                    pass
            os.rmdir(temp_dir)
        except OSError:
            pass
    return results


def run_ndl_ocr_on_qimage(
    qimg: QImage,
    fix_numeric: bool = True,
    cancel_event: Optional[threading.Event] = None,
    numeric_only: bool = False,
    download_confirmed: bool = False,
) -> List[Dict[str, Any]]:
    if qimg.isNull() or qimg.width() <= 0 or qimg.height() <= 0:
        return []
    batch_res = run_ndl_ocr_batch_on_qimages(
        [qimg], fix_numeric=fix_numeric, cancel_event=cancel_event,
        numeric_only=numeric_only, download_confirmed=download_confirmed,
    )
    return batch_res[0] if batch_res else []
