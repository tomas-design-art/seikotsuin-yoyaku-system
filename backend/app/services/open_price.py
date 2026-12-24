"""確認への返事に付いた、料金・キャンセル料の話の読み取り。文だけを見る。

- 尋ねている・料金しだいだと言っている間は、「はい」と一緒でも予約・変更・取消を実行しない（正解 CD106・CD107）。
  「料金は分かっているのでお願いします」のように、尋ねても条件にしてもいない文は数えない。
- キャンセル料がかかるかには、院の決まり（院長 2026-12-24）を決まった文で答える（正解 CD112・A84）。
"""
from __future__ import annotations

import re
import unicodedata

from app.services.confirm_words import CANCEL_WORDS
from app.services.line_facts import ASKS_THE_PRICE

CANCEL_FEE_GUIDANCE = (
    "キャンセル料はかかりません。\n"
    "ただ、キャンセルがあまりにも多い場合は、ご予約をお断りし、当日のご予約のみとさせていただく場合がございます。\n"
    "キャンセルは、分かり次第早めにご連絡いただけますと幸いです。"
)

_PRICE = re.compile(ASKS_THE_PRICE + r"|お金|代金")
_CANCEL_FEE = re.compile(r"(?:キャンセル|取り?消し?)(?:料|代|の?(?:費用|手数料))")
# 尋ねている・料金しだいだと言っている形（「かかりますか」「教えて」「かからないなら」「かかりませんよね」「いくら」）
_OPEN = re.compile(
    r"[?？]|か(?:ね|な)?[。．、,\s]*$|教え(?!ていただい|てもらっ)|知りた|(?:聞|伺)(?!い(?:て(?:い(?:る|ま|た)|ま|お(?:り|る))|た)|っ(?:て(?:い|お|ま)|た))"
    r"|かどうか|なら|たら|れば|よね|っけ|でしょう|だろう"
)
_ASKING_WORD = re.compile(r"いくら|何円")
_KNOWS = re.compile(r"(?:分か|わか|知)っ|(?:聞い|伺っ)て|存じ|承知|了承|把握")
# 「キャンセルしたいのですが、」「キャンセルしたいんですけどキャンセル料は」の、前置きの切れ目
_LEAD_IN = re.compile(r".+?(?:です|ます|だ|い)(?:が|けれども?|けど)[、,\s]*|.+$", re.DOTALL)
# 「キャンセル料がかからないならキャンセルしたいです」の、料金の条件の切れ目
_ON_CONDITION = re.compile(r"(?:なら(?!な)ば?|たら|れば)[、,\s]*")


def comma_parts(text: str | None) -> list[str]:
    """文を 。や 、 で区切ったひと区切りずつに分ける（区切りの記号は、前の区切りの終わりに残す）。"""
    return re.findall(r"[^。．！!？?、,\n]+[。．！!？?、,\n]*", unicodedata.normalize("NFKC", text or ""))


def _is_open(part: str) -> bool:
    return bool(_OPEN.search(part) or (_ASKING_WORD.search(part) and not _KNOWS.search(part)))


def _about_cancel_fee(part: str) -> bool:
    """「キャンセル料」と、「取り消しに料金はかかりますか」「キャンセルするといくらかかりますか」。"""
    return bool(_CANCEL_FEE.search(part) or (_PRICE.search(part) and CANCEL_WORDS.search(part)))


def _clauses(text: str | None) -> list[str]:
    return [clause for part in comma_parts(text) for clause in _LEAD_IN.findall(part)]


def asks_cancel_fee(text: str | None) -> bool:
    """キャンセル料がかかるか・いくらかを尋ねている（条件にしている）文か。"""
    return any(_about_cancel_fee(clause) and _is_open(clause) for clause in _clauses(text))


def _after_the_condition(clause: str) -> str:
    """料金を条件にした部分のあとに続く用件（「かからないなら」のあとの「キャンセルしたいです」）。尋ねる文なら空。"""
    price = _CANCEL_FEE.search(clause) or _PRICE.search(clause)
    condition = _ON_CONDITION.search(clause, price.end()) if price else None
    rest = clause[condition.end():] if condition else ""
    return "" if _is_open(rest) else rest


def beside_the_cancel_fee(text: str | None) -> str:
    """キャンセル料を尋ねている部分を除いた、残りの文。無ければ空。"""
    kept = (
        _after_the_condition(clause) if _about_cancel_fee(clause) and _is_open(clause) else clause for clause in _clauses(text)
    )
    return "".join(kept).strip().rstrip("、,")


def asks_the_price(text: str | None) -> bool:
    """料金（キャンセル料のほか）を尋ねている・料金しだいだと言っている文か。"""
    return any(_PRICE.search(part) and _is_open(part) for part in comma_parts(text) if not _about_cancel_fee(part))


def beside_the_price(text: str | None) -> str:
    """料金の話をしている部分（。や、で区切ったひと区切り）を除いた、残りの文。料金の言葉が無ければ文の全体。"""
    return "".join(part for part in comma_parts(text) if not _PRICE.search(part)).strip().rstrip("、,")
