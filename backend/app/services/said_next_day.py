"""「翌日で」「次の日に」「前の日に変えてください」を、話している日から数えて日付にする（正解 D8・D13）。

本物の AI は、この言い方を今日から数えることが多い（今日 12/16、確認が 12/17 のとき、「次の日で」を 12/17 と返した。
2026-12-25 の会話のテストで 6 回中 6 回）。数えるのは計算なので、プログラムが決める。

Claude Code が決めたこと：
- 数えるのは、その日を希望として言っているときだけ。「次の日が早いので」「翌日仕事なので」のような理由や、
  「次の日も」（いまの希望に足す言い方）は数えず、今までどおり AI の読み取りを使う。
- 同じ文にほかの日付があれば数えない（「20日の次の日」）。ただし「17日の予約を次の日に」のように、
  今ある予約を日付で指しているときは、その予約の日から数える。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, timedelta

from app.utils.normalize import normalize_input_text

_NEXT = r"(?:次|つぎ)"
_WANTED = (
    r"(?=\s*(?:"
    r"$|[、。,.！!？?…〜~]"
    r"|に\s*(?:$|[、。,.！!？?]|\d|変|替|換|ずら|移|動か|振|延|し(?:て|た|ます)|お?願い|でき|出来|お?取|とれ|入れ|予約|行|伺|空|午前|午後)"
    r"|で|へ|を\s*(?:希望|お願い)"
    r"|の\s*(?:同じ|おな|午前|午後|朝(?![がは])|お?昼|夕|夜|\d|[一二三四五六七八九十]+時|方|ほう)"
    r"|は\s*(?:空|あい|どう|いかが|大丈夫|いけ|行け|取れ|とれ|予約|\d|午前|午後|[?？])"
    r"|希望|お願い|空い|あい|同じ|午前|午後|\d))"
)
_SAID = re.compile(
    rf"(?:(?P<two>翌々日|{_NEXT}の{_NEXT}の日)|(?P<next>翌日|{_NEXT}の日|あくる日|明くる日)|(?P<before>前の日|前日)){_WANTED}"
)
_STEPS = {"two": 2, "next": 1, "before": -1}


def says_next_day(text: str | None) -> bool:
    """「翌日」「次の日」「前の日」を、希望として言っているか。"""
    return _SAID.search(normalize_input_text(text)) is not None


def day_next_to(
    text: str | None, *, discussed: date | None, named_booking: date | None, today: date, says_a_date: Callable[[str], bool]
) -> date | None:
    """「次の日」などが指す日。数えられない文・過ぎた日になる文は None（AI の読み取りのまま）。

    discussed は話している日（下書きの日、無ければ今の予約の日）、named_booking は「17日の予約を」と日付で指した予約の日。
    """
    body = normalize_input_text(text)
    said = _SAID.search(body)
    if said is None:
        return None
    base, before, after = discussed, body[: said.start()], body[said.end():]
    if says_a_date(after):
        return None
    if says_a_date(before):
        booking = before.rfind("予約")
        if booking < 0 or says_a_date(before[booking:]):
            return None
        base = named_booking
    if base is None:
        return None
    day = base + timedelta(days=_STEPS[said.lastgroup])
    return day if day >= today else None
