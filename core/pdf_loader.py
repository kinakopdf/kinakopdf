# -*- coding: utf-8 -*-
import re
from pathlib import Path
from typing import Callable, List, Optional, Tuple
import fitz

from core import logger
from core.geometry import FITZ_LOCK


def natural_sort_key(text: str):
    return [int(c) if c.isdigit() else c.lower() for c in re.split(r"(\d+)", str(text))]


# フォルダ一括読み込みの上限（監査 U4 中2）。
# 上限なしのままでは、巨大なフォルダの読み込みが UI を長時間固まらせたり
# メモリを食い潰したりする。件数・合計サイズは読み込み前に検査し、
# 1ファイルのサイズと総ページ数は読み込み中に検査する。
# 注意: 合計 500MB は入力全体の上限で、ピークメモリの上限ではない。
# 各ファイルは read_bytes() で全体をメモリに読んでから開くため、ピークは
# 1ファイル分（上限 100MB）に結合中の文書分を加えた程度になる。
# 注意: 合計サイズには、1ファイル上限でスキップされるファイルのサイズを
# 含めない。含めてしまうと、巨大ファイル1件があるだけで他の小さい
# ファイルまで全体拒否になってしまう（main の移植元の欠陥をここで直す）。
MAX_FOLDER_FILES = 200
MAX_FOLDER_FILE_BYTES = 100 * 1024 * 1024  # 1ファイル 100MB
MAX_FOLDER_TOTAL_BYTES = 500 * 1024 * 1024  # 合計 500MB
MAX_FOLDER_TOTAL_PAGES = 2000


class FolderLoadError(Exception):
    """フォルダ一括読み込みの失敗（呼び出し側で表示するための基底）。"""


class FolderNotReadableError(FolderLoadError):
    """フォルダの一覧が取得できない（権限なし等）。"""


class FolderLoadLimitError(FolderLoadError):
    """件数・合計サイズの上限を超えた。"""


class FolderLoadCancelled(FolderLoadError):
    """読み込み中にユーザーがキャンセルした。"""


def find_pdf_files_in_folder(folder_path: str) -> Tuple[List[str], List[Tuple[str, str]]]:
    """フォルダ直下の PDF 一覧を返す。

    戻り値は (PDFパス一覧, 除外したエントリ一覧)。
    除外したエントリは (ファイル名, 理由) で、フォルダ外を指す
    シンボリックリンクだけを報告する。隠しファイル（ドット始まり）は
    黙って除外する。
    読み取り権限がない等で一覧が取得できない場合は
    FolderNotReadableError を送出する（呼び出し側で表示する）。
    """
    p = Path(folder_path)
    if not p.is_dir():
        return [], []
    try:
        folder_resolved = p.resolve()
    except OSError as exc:
        raise FolderNotReadableError(
            f"フォルダを開けませんでした: {folder_path} ({exc})"
        ) from exc
    try:
        entries = list(p.iterdir())
    except OSError as exc:
        raise FolderNotReadableError(
            f"フォルダを開けませんでした: {folder_path} ({exc})"
        ) from exc
    pdf_files: List[str] = []
    seen: set = set()
    excluded: List[Tuple[str, str]] = []
    for f in entries:
        try:
            if not f.is_file():
                continue
            if f.suffix.lower() != ".pdf":
                continue
            if f.name.startswith("."):
                continue
            target = f.resolve()
            if not target.is_relative_to(folder_resolved):
                excluded.append(
                    (f.name, "フォルダ外を指すシンボリックリンクのため除外しました")
                )
                continue
        except OSError:
            # 途中で消えた・読めないエントリは黙って飛ばす。
            continue
        # フォルダ内を指すリンクは実ファイルと同じ解決パスになるため、
        # 同じファイルを二重に結合しないよう重複を除く。巨大フォルダで
        # リストの線形探索が二乗オーダーにならないよう集合で判定する。
        target_str = str(target)
        if target_str not in seen:
            seen.add(target_str)
            pdf_files.append(target_str)
    pdf_files.sort(key=natural_sort_key)
    return pdf_files, excluded


def load_folder_as_merged_document(
    folder_path: str,
    password_callback=None,
    progress_callback: Optional[Callable[[int, int, int], bool]] = None,
) -> Tuple[Optional[fitz.Document], List[Tuple[str, int, int]], List[Tuple[str, str]]]:
    """フォルダ内の PDF を 1 文書に結合して返す。

    戻り値は (結合文書, ファイル一覧, スキップしたファイル一覧) の 3 要素。
    スキップしたファイルは (ファイル名, 理由) の一覧で返す（audit #9）。
    理由は "encrypted (password required)" / "wrong password" /
    "password entry cancelled" / "0 pages" / "unreadable or corrupt file (...)" /
    "file too large (...)" / "total page limit exceeded (...)" /
    "フォルダ外を指すシンボリックリンクのため除外しました" のいずれか。
    読み込めたファイルが 1 つも無い場合は文書は None。

    上限: ファイル数 MAX_FOLDER_FILES 件、合計サイズ
    MAX_FOLDER_TOTAL_BYTES を超えると FolderLoadLimitError を送出する。
    1ファイル MAX_FOLDER_FILE_BYTES 超はスキップし、総ページ数
    MAX_FOLDER_TOTAL_PAGES 超のファイルはスキップする。合計サイズの
    検査では、1ファイル上限でスキップされるファイルのサイズは
    合計に入れない。

    progress_callback は進捗表示・キャンセル用で、(済み件数, 全件数,
    結合済みページ数) を受け取り、続ける場合 True、やめる場合 False を
    返す。False が返ると FolderLoadCancelled を送出する。
    権限なし等でフォルダの一覧が取れない場合は FolderNotReadableError。
    """
    pdf_paths, excluded = find_pdf_files_in_folder(folder_path)
    skipped: List[Tuple[str, str]] = list(excluded)
    if not pdf_paths:
        return None, [], skipped
    if len(pdf_paths) > MAX_FOLDER_FILES:
        raise FolderLoadLimitError(
            f"フォルダ内の PDF が {len(pdf_paths)} 件あり、上限 {MAX_FOLDER_FILES} 件を"
            "超えています。フォルダを分けるか、不要なファイルを除いてください。"
        )
    sizes = {}
    oversize: set = set()
    total_bytes = 0
    for fp in pdf_paths:
        try:
            size = Path(fp).stat().st_size
        except OSError:
            size = 0
        sizes[fp] = size
        if size > MAX_FOLDER_FILE_BYTES:
            oversize.add(fp)
        else:
            total_bytes += size
    if total_bytes > MAX_FOLDER_TOTAL_BYTES:
        raise FolderLoadLimitError(
            f"フォルダ内の PDF の合計サイズが {total_bytes / (1024 * 1024):.1f} MB あり、"
            f"上限 {MAX_FOLDER_TOTAL_BYTES // (1024 * 1024)} MB を超えています。"
        )

    with FITZ_LOCK:
        combined_doc = fitz.open()
    file_manifest = []

    current_page_offset = 0
    try:
        if progress_callback is not None:
            if not progress_callback(0, len(pdf_paths), 0):
                raise FolderLoadCancelled()
        for index, fp in enumerate(pdf_paths):
            name = Path(fp).name
            if fp in oversize:
                skipped.append(
                    (
                        name,
                        "file too large "
                        f"({sizes[fp] / (1024 * 1024):.1f} MB > "
                        f"{MAX_FOLDER_FILE_BYTES // (1024 * 1024)} MB)",
                    )
                )
            else:
                doc = None
                try:
                    data = Path(fp).read_bytes()
                    with FITZ_LOCK:
                        doc = fitz.open(stream=data, filetype="pdf")
                        needs_pass = doc.needs_pass

                    if needs_pass:
                        if password_callback:
                            res = password_callback(name)
                            if isinstance(res, tuple):
                                pwd, ok = res
                                if not ok:
                                    skipped.append((name, "password entry cancelled"))
                                    continue
                            else:
                                pwd = res
                            if not pwd:
                                skipped.append((name, "encrypted (password required)"))
                                continue
                            with FITZ_LOCK:
                                auth_ok = bool(doc.authenticate(pwd))
                            if not auth_ok:
                                skipped.append((name, "wrong password"))
                                continue
                        else:
                            skipped.append((name, "encrypted (password required)"))
                            continue

                    with FITZ_LOCK:
                        page_count = len(doc)
                        if page_count > 0:
                            if current_page_offset + page_count > MAX_FOLDER_TOTAL_PAGES:
                                skipped.append(
                                    (
                                        name,
                                        "total page limit exceeded "
                                        f"({MAX_FOLDER_TOTAL_PAGES} pages)",
                                    )
                                )
                            else:
                                combined_doc.insert_pdf(doc)
                                file_manifest.append(
                                    (name, current_page_offset, current_page_offset + page_count - 1)
                                )
                                current_page_offset += page_count
                        else:
                            skipped.append((name, "0 pages"))
                except Exception as exc:
                    logger.debug("Failed to load PDF file in folder: %s", fp, exc_info=True)
                    skipped.append((name, f"unreadable or corrupt file ({exc})"))
                    continue
                finally:
                    if doc is not None:
                        try:
                            with FITZ_LOCK:
                                doc.close()
                        except Exception:
                            logger.debug("Failed to close temporary PDF doc in loader", exc_info=True)
            if progress_callback is not None:
                if not progress_callback(index + 1, len(pdf_paths), current_page_offset):
                    raise FolderLoadCancelled()
    except FolderLoadCancelled:
        with FITZ_LOCK:
            combined_doc.close()
        raise

    with FITZ_LOCK:
        if len(combined_doc) == 0:
            combined_doc.close()
            return None, [], skipped

    return combined_doc, file_manifest, skipped
