# -*- coding: utf-8 -*-
"""個人情報パターンの検出（保存時のメタデータ掃除用）。

main の core/accounting_tools.py（監査 U3、コミット 08f7ca5）から、
保存時のメタデータ掃除に必要な検出部分だけを抜き出したもの。
証憑 OCR・電帳法リネーム・複数 PDF 検索などの機能群は含まない
（多機能版の機能はスリム安定版に入れない、という MIWA の線引きのため）。

save_safely（core/pdf_engine.py）はここを呼んで、作者・件名などの
メタデータに残った電話番号・メールアドレス・マイナンバー・口座番号の
部分だけを取り除く。値全体が個人情報なら項目ごと落とす。
"""
import re
import unicodedata

_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


def _norm(text: str) -> str:
    """全角数字・全角スペースなどを半角に正規化する。"""
    if not text:
        return ""
    return unicodedata.normalize("NFKC", str(text))


def _to_half_digits(text: str) -> str:
    return str(text).translate(_FULLWIDTH_DIGITS)


def _remove_normalized_match(value: str, matched: str) -> str:
    """正規化（NFKC）後の文字列で見つかった matched を、生文字列から取り除く。

    検出は _norm 済みの文字列で行うため、matched は正規化済み（半角）。
    生文字列は全角のままのことがあり、正規化後の位置と生文字列の位置は
    ずれるため、正規化後の各文字が生文字列の何文字目に対応するかを
    たどってから取り除く。matched 以外の生文字列の部分は変えない。
    見つからなければ value をそのまま返す。
    """
    if not value or not matched:
        return value
    raw_index = []
    for i, ch in enumerate(value):
        for _ in unicodedata.normalize("NFKC", ch):
            raw_index.append(i)
    norm = "".join(unicodedata.normalize("NFKC", ch) for ch in value)
    parts = []
    cursor_raw = 0
    cursor_norm = 0
    while True:
        pos = norm.find(matched, cursor_norm)
        if pos < 0:
            break
        end = pos + len(matched)
        start_raw = raw_index[pos]
        end_raw = raw_index[end - 1]
        parts.append(value[cursor_raw:start_raw])
        cursor_raw = end_raw + 1
        cursor_norm = end
    parts.append(value[cursor_raw:])
    return "".join(parts)


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE_HYPHEN_RE = re.compile(r"0\d{1,4}-\d{1,4}-\d{4}")
_PHONE_MOBILE_RE = re.compile(r"(?<!\d)(?:090|080|070|050)\d{8}(?!\d)")
# ハイフンなし固定電話（03 + 8桁など、10桁）。携帯の11桁とは長さが違う。
_PHONE_PLAIN_RE = re.compile(r"(?<!\d)0\d{9}(?!\d)")
# マイナンバーは12桁。単独の12桁は他の番号と紛らわしいため、
# 「マイナンバー」「個人番号」の表示が近くにある場合か、
# 検査用数字（チェックディジット）が一致する場合にだけ候補にする。
_MY_NUMBER_RE = re.compile(r"(?<!\d)(\d{12})(?!\d)")
# マイナンバーの区切り表記（1234 5678 9012 / 1234-5678-9012）。
# _norm（NFKC）で全角数字・全角ハイフンは半角になっている前提。
_MY_NUMBER_SEP_RE = re.compile(
    r"(?<!\d)(\d{4})[\s\-‐‑ー]{1,3}(\d{4})[\s\-‐‑ー]{1,3}(\d{4})(?!\d)")
_MY_NUMBER_LABEL_RE = re.compile(r"(マイナンバー|個人番号)")
# 口座番号は7桁が一般的。ラベル付きのものだけ候補にする（単独の7桁は誤検出が多いため）。
# ラベルと数字が別行などで離れていても、ラベルの後ろ60文字以内にある7桁を拾う。
_BANK_LABEL_RE = re.compile(r"(?:口座番号|普通預金|当座預金|口座)")
_BANK_DIGITS_RE = re.compile(r"(?<!\d)(\d{7})(?!\d)")
_BANK_WINDOW = 60
# 別件の番号ラベル（Quick R1 指摘【6】の誤検出対策）。
# 「口座のご案内です。受付番号は1234567です」の 1234567 や、
# 「受付番号 0123456789」の 0123456789 のように、数字の直前に
# これらのラベルがある場合は口座番号・電話番号の候補から外す。
_NEGATIVE_NUMBER_LABELS = (
    r"受付番号|注文番号|整理番号|品番|管理番号|顧客番号|会員番号|"
    r"伝票番号|申込番号|予約番号"
)
_NEGATIVE_NUMBER_LABEL_RE = re.compile(
    r"(?:" + _NEGATIVE_NUMBER_LABELS + r")")
_NEGATIVE_NUMBER_LABEL_END_RE = re.compile(
    r"(?:" + _NEGATIVE_NUMBER_LABELS + r")[はの：:・\s]*$")


def _looks_like_dummy_number(digits: str) -> bool:
    """検査用・ダミーらしい数字の並びかどうか。

    0123456789（0〜9の昇順）、9876543210（降順）、0000000000
    （ゾロ目）のように、実在の電話番号としてはまず現れない並びの
    場合に真を返す。否定ラベル直後の平文10桁を候補から外すのは
    この場合だけにする（Quick R1b 指摘【5】）。
    """
    digits = str(digits or "")
    if len(digits) < 2:
        return False
    if len(set(digits)) == 1:
        return True
    nums = [int(ch) for ch in digits]
    ascending = all(nums[i + 1] == nums[i] + 1 for i in range(len(nums) - 1))
    descending = all(nums[i + 1] == nums[i] - 1 for i in range(len(nums) - 1))
    return ascending or descending


def _preceded_by_negative_label(text_norm, start, window=12):
    """数字の開始位置の直前に別件の番号ラベルがあるかどうか。

    「受付番号 0123456789」「品番 0123456789」「受付番号は0123456789」
    のように、ラベル＋助詞／空白を挟んで数字が続く場合に真を返す。
    """
    before = text_norm[max(0, start - window):start]
    return _NEGATIVE_NUMBER_LABEL_END_RE.search(before) is not None


def compute_my_number_check_digit(base11: str) -> int:
    """マイナンバー（12桁）の検査用数字を計算する（行政手続における特定の個人を
    識別するための番号の利用等に関する法律の算式）。

    base11: 検査用数字を除いた11桁。右端から 2,3,4,5,6,7,2,3,4,5,6 を掛けて
    合計し、11で割った余りが0または1なら検査用数字は0、2以上なら11から余りを引く。
    """
    digits = _to_half_digits(str(base11)).strip()
    if not re.fullmatch(r"\d{11}", digits):
        raise ValueError("基礎番号は11桁の数字で指定してください。")
    weights = [2, 3, 4, 5, 6, 7, 2, 3, 4, 5, 6]
    total = sum(int(ch) * w for ch, w in zip(reversed(digits), weights))
    remainder = total % 11
    if remainder <= 1:
        return 0
    return 11 - remainder


def validate_my_number(number: str) -> dict:
    """12桁の数字がマイナンバーの検査用数字として正しいか確認する。"""
    digits = _to_half_digits(str(number or "")).strip()
    digits = re.sub(r"[^0-9]", "", digits)
    if not re.fullmatch(r"\d{12}", digits):
        return {"number": digits, "valid": False,
                "reason": "12桁の数字ではありません。"}
    expected = compute_my_number_check_digit(digits[:11])
    given = int(digits[11])
    if given == expected:
        return {"number": digits, "valid": True,
                "reason": "検査用数字が一致します。ただし、実在の番号かどうかは分かりません。"}
    return {"number": digits, "valid": False,
            "reason": f"検査用数字が一致しません（末尾は {given} ですが、計算上は {expected} です）。"}


def _iter_pii_matches(text_norm):
    """正規化済みテキスト中の個人情報パターン一致を
    (kind, matched_text, note) のタプルで列挙する。
    保存時のメタデータ除去判定で使う。
    否定ラベルによる除外は、強い電話パターン（ハイフン付き・携帯）と
    ダミーらしくない平文10桁には適用しない（Quick R1b 指摘【5】）。
    """
    for m in _EMAIL_RE.finditer(text_norm):
        yield ("email", m.group(0), "")
    # ハイフン付き電話と携帯は、それ自体が電話である確度が高いため、
    # 否定ラベル（受付番号など）が前にあっても候補に残す。
    for m in _PHONE_HYPHEN_RE.finditer(text_norm):
        yield ("phone", m.group(0), "")
    for m in _PHONE_MOBILE_RE.finditer(text_norm):
        yield ("phone", m.group(0), "")
    # 平文10桁は、否定ラベルの直後にあっても、ダミーらしい並び
    # （0123456789 のような連番・ゾロ目）でない限り候補に残す。
    for m in _PHONE_PLAIN_RE.finditer(text_norm):
        if (_preceded_by_negative_label(text_norm, m.start())
                and _looks_like_dummy_number(m.group(0))):
            continue
        yield ("phone", m.group(0), "")
    # 口座番号（ラベル付き7桁。ラベルと数字が離れていても拾う）
    for label_m in _BANK_LABEL_RE.finditer(text_norm):
        window = text_norm[label_m.end():label_m.end() + _BANK_WINDOW]
        # 窓内の7桁を順に見て、否定ラベルの付いていないものを拾う。
        # 否定ラベル付きの7桁は飛ばして次を探す（連鎖見逃しの防止）。
        prev_end = 0
        for digits_m in _BANK_DIGITS_RE.finditer(window):
            if _NEGATIVE_NUMBER_LABEL_RE.search(window[prev_end:digits_m.start()]):
                prev_end = digits_m.end()
                continue
            yield ("bank_account", digits_m.group(1),
                   "「口座番号」などの表示の近くにある7桁")
            break
    # マイナンバー（12桁：ラベル付き、または検査用数字が一致するもの）
    has_label = bool(_MY_NUMBER_LABEL_RE.search(text_norm))
    for m in _MY_NUMBER_RE.finditer(text_norm):
        digits = m.group(1)
        check = validate_my_number(digits)
        if has_label or check["valid"]:
            yield ("my_number", digits,
                   "検査用数字が一致" if check["valid"] else "「マイナンバー」の表示あり")
    for m in _MY_NUMBER_SEP_RE.finditer(text_norm):
        digits = m.group(1) + m.group(2) + m.group(3)
        check = validate_my_number(digits)
        if has_label or check["valid"]:
            yield ("my_number", m.group(0),
                   "検査用数字が一致" if check["valid"] else "「マイナンバー」の表示あり")
