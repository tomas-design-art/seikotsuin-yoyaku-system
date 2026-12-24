"""患者さんの言った時刻（「3時」「明日の3時半」）を、午前と午後のどちらで読むかを決める唯一の場所（正解 CD56・D13・D8）。

決めごと（CD56）：
- 午前・午後を言わない時刻は、その日の診療時間に合うほうで読む（9〜20時の日の「3時」は 15:00）。
- 両方合う時刻（9時・10時など）は、午前と読む。
- 「午前」「午後」「朝」「夕方」などを言っているときは、それに従う。

AI の読み取りは揺れる（同じ「3時」を 03:00 とも 15:00 とも返す）。ここは本文の言葉と診療時間だけを見て、
AI がどちらを返しても同じ時刻にそろえる。本文に無い時刻を作ることはしない。

Claude Code が決めたこと：
- 「合うほう」は、診療時間からはみ出す分数が少ないほうで決める（同じなら午前）。両方とも合わない時刻
  （土曜〔〜19時〕の「7時」・休日の短い診療の「3時」）も、同じ1つの決まりで 19:00・15:00 と読める。
- 見せている候補・確認している枠・今ある予約の時刻と、片方の読みだけが同じなら、その読みを採る
  （スタッフが開院前の 8:00 に入れた予約への「8時の予約」は 8:00）。
- 時刻の幅を言うとき（「午後2時か3時」「午後8時から9時」）、あとの時刻に「午後」が無くても同じ側で読む。
- 0時台も同じ決まりで読む（「午後0時半」「0時半」は 12:30、「午前0時」は 0:00）。「夜の12時」は、昼の12時ではなく 0:00。
- 「3時間」「1時間で」は長さで、時刻ではない。中国語の「3点」は、かなの無い文だけで時刻と読む（「気になる所が3点あります」）。
"""
from __future__ import annotations

import logging
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.weekly_schedule import WeeklySchedule
from app.services.business_hours import get_business_hours_for_date
from app.services.confirmation import only_bounds_the_wish
from app.utils.normalize import kanji_counts_to_ascii, normalize_input_text

logger = logging.getLogger(__name__)

_HALF_DAY = 12 * 60
# 診療時間の設定が1つも引けなかったときの幅（business_hours.py の既定と同じ 9:00〜20:00）
_USUAL_HOURS = (9 * 60, 20 * 60)

_AM_WORD = r"(?:早朝|午前中?|今朝|明朝|朝|上午|早上)"
_PM_WORD = r"(?:午後|夕方|今夜|今晩|夜|晩|お?昼(?:過ぎ|すぎ)?|下午|晚上|中午)"
_NOON_WORD = re.compile(r"昼|中午")
_NIGHT_WORD = re.compile(r"夜|晩|晚")
# 「AM10時」「PM3時」。「10am、3時」の am は、前の時刻のもの
_MARK_BEFORE = re.compile(
    rf"(?:(?P<am>{_AM_WORD}|(?<!\d)(?<!\d\s)(?i:am))|(?P<pm>{_PM_WORD}|(?<!\d)(?<!\d\s)(?i:pm)))(?:の|中の|、|,|\s)*$"
)
_MARK_AFTER = re.compile(
    r"\s*(?:o'?clock)?\s*(?:(?P<am>a\.?m\b)|(?P<pm>p\.?m\b)|in the (?:(?P<am2>morning)|(?P<pm2>afternoon|evening)))", re.IGNORECASE
)

# 「N時」「Nじ」「N時半」「N時M分」「N:MM」「2、3時」の2・「N点」「3 o'clock」「at 3」「3pm」。「3時間」は長さなので入れない
# （「3時間に合いますか」は 3時）。
_HOUR = r"(?<![\d:./])(?P<h{0}>\d{{1,2}})"
_CLOCK = re.compile(
    _HOUR.format(1) + r"\s*(?:時(?!間(?!に[合あ]))|じ(?![ゃゅょ]|かん)|[点點])\s*(?:(?P<half>半|はん)|(?P<m1>\d{1,2})\s*分(?P<ago>前)?|(?P<m2>[0-5]\d)(?!\d))?"
    r"|" + _HOUR.format(2) + r":(?P<m3>[0-5]\d)(?!\d)"
    r"|" + _HOUR.format(3) + r"(?=\s*(?:o'?clock|[ap]\.?m\b))"
    r"|\b(?:at|from|to|until|by|around)\s+(?P<h4>\d{1,2})(?![\d:/.]|\s*(?:min|people|person))",
    re.IGNORECASE,
)
# 「2、3時」「2〜3時」「2時か3時」の、「時」の付かない前の数字
_LIST_HEAD = re.compile(r"(?<![\d/月:.])(?P<h>\d{1,2})\s*(?P<joint>[、,]|[~〜\-]|か|or|to)\s*(?=(?P<next>\d{1,2})\s*時(?!間))", re.IGNORECASE)
# 1つ前の時刻から続けて言っている（「午後2時か3時」「午後8時から9時」）
_JOINED = re.compile(r"\s*(?:頃|ごろ|くらい|ぐらい)?\s*(?:か|や|、|,|から|~|〜|-|または|もしくは|or|and|to)\s*", re.IGNORECASE)

_HOURS_LONG = re.compile(r"(?<![\d:./])(\d{1,2})\s*時間(?!に[合あ])\s*(半)?")
# 「1時間後」「1時間遅らせて」は、長さではなく時刻をずらす話
_SHIFTS = re.compile(r"時間(?:半)?[^。、\n]{0,6}?(?:後|遅|早|前|ずら|繰)")
_KANA = re.compile(r"[ぁ-ゖァ-ヺ]")
_JAPANESE = re.compile(r"[぀-ヿ一-鿿]")
_MORNING = re.compile(rf"{_AM_WORD}|\b(?:morning|a\.?m)\b", re.IGNORECASE)
# 「3時までに終わりたい」の3時は、施術の終わり
_DONE_BY = re.compile(r"\s*(?:頃|ごろ|くらい|ぐらい)?まで(?:に(?:は)?)?\s*(?:に|で)?\s*(?:全部|施術|施術が|施術を)?\s*(?:終|おわ|済|帰|出[たなれ]|抜け|上が|あが)")
_PART_OF_DAY = re.compile(rf"{_AM_WORD}|{_PM_WORD}|正午|最後|最初|一番|すぐ|今から|これから")


@dataclass(frozen=True)
class SaidClock:
    """本文に出てきた時刻1つ。minutes は言われたままの分（「3時半」＝210）。side は am・pm・None（言っていない）。

    is_bound は「3時まで」「3時以降」「3時以外」のように、頼んだ開始時刻ではない言い方か。is_end は「3時までに終わりたい」。
    """

    minutes: int
    side: str | None
    is_bound: bool = False
    is_end: bool = False

    @property
    def is_open_to_both(self) -> bool:
        return self.side is None and self.minutes < _HALF_DAY


def said_clocks(text: str | None) -> list[SaidClock]:
    """本文に出てくる時刻を、出てきた順に返す。"""
    body = kanji_counts_to_ascii(normalize_input_text(text))
    found: list[tuple[int, int, int]] = []  # 始まり・終わり・分
    has_kana = _KANA.search(body) is not None
    for match in _CLOCK.finditer(body):
        if has_kana and re.search(r"[点點]", match.group(0)):
            continue
        hour = int(next(match.group(name) for name in ("h1", "h2", "h3", "h4") if match.group(name)))
        minute = 30 if match.group("half") else int(match.group("m1") or match.group("m2") or match.group("m3") or 0)
        if match.group("ago"):
            minute = -minute
        if hour <= 24 and minute < 60:
            found.append((match.start(), match.end(), hour * 60 + minute))
    for match in _LIST_HEAD.finditer(body):
        hour, following = int(match.group("h")), int(match.group("next"))
        beside = following == hour + 1 if match.group("joint") in "、," else following > hour
        if beside and hour <= 24:
            found.append((match.start(), match.start("joint"), hour * 60))
    found.sort()

    clocks: list[SaidClock] = []
    for index, (begin, end, minutes) in enumerate(found):
        before = _MARK_BEFORE.search(body[:begin])
        after = _MARK_AFTER.match(body, end)
        side = None
        if after:
            side = "am" if after.group("am") or after.group("am2") else "pm"
        elif before:
            late_morning = minutes >= 10 * 60 and _NOON_WORD.search(before.group(0))  # 「お昼の11時」
            side = "am" if before.group("am") or late_morning else "pm"
            if _NIGHT_WORD.search(before.group(0)) and minutes % _HALF_DAY < 60:  # 「夜の12時」「夜0時」
                minutes, side = minutes % _HALF_DAY, "am"
        elif index and minutes >= found[index - 1][2] and _JOINED.fullmatch(body[found[index - 1][1] : begin]):
            side = clocks[-1].side
        rest = body[end:]
        clocks.append(SaidClock(minutes, side, only_bounds_the_wish(rest), _DONE_BY.match(rest) is not None))
    return clocks


def read_clock(clock: SaidClock, opening: tuple[int, int], known: Collection[int] = ()) -> int:
    """時刻1つを、0時からの分にする。opening は（開院, 閉院）の分、known はいま話している枠・予約の開始の分。"""
    early, late = clock.minutes, clock.minutes + _HALF_DAY
    if early >= _HALF_DAY:
        return early
    if clock.side:
        return early if clock.side == "am" else late
    if (early in known) != (late in known):
        return early if early in known else late
    opens, closes = opening
    return min((early, late), key=lambda value: max(opens - value, value - closes, 0))


def asks_for_clock(text: str | None, value: object) -> bool:
    """本文が、その時刻（12時間のずれは問わない）を希望の時刻として言っているか。「午後3時で」と 15:00 は True、「3時までに」は False。"""
    minutes = _to_minutes(value)
    return minutes is not None and any(
        (clock.minutes - minutes) % _HALF_DAY == 0 and not clock.is_bound for clock in said_clocks(text)
    )


def needs_opening_hours(text: str | None) -> bool:
    """診療時間を見ないと、午前か午後か決まらない時刻が本文にあるか。"""
    return any(clock.is_open_to_both for clock in said_clocks(text))


def _to_minutes(value: object) -> int | None:
    match = re.match(r"(\d{1,2}):(\d{2})", str(value or ""))
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def _to_date(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _to_text(minutes: int) -> str:
    minutes %= 2 * _HALF_DAY  # 「24時」は 00:00
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def as_said(text: str | None, value: object, opening: tuple[int, int], known: Collection[int] = ()) -> str | None:
    """AI の返した時刻を、本文で言われた時刻の読みにそろえる。本文に対応する時刻が無ければ None（値はそのまま使う）。

    「3時ちょっと前」「2、3時ごろ」のように、言われた時刻から1時間以内の、診療時間の外の値も、同じ側（午前・午後）にそろえる。
    """
    minutes = _to_minutes(value)
    if minutes is None:
        return None
    spoken = [read_clock(clock, opening, known) for clock in said_clocks(text)]
    if minutes in spoken:
        return _to_text(minutes)
    for said in spoken:
        if (said - minutes) % _HALF_DAY == 0:
            return _to_text(said)
    if not opening[0] <= minutes <= opening[1]:
        other = (minutes + _HALF_DAY) % (24 * 60)
        if any(abs(other - said) <= 60 for said in spoken):
            return _to_text(other)
    return None


def is_only_a_length(text: str | None, value: object) -> bool:
    """AI の返した時刻が、「1時間で」のような長さの言葉を時刻と読んだものか（本文に時刻が無い）。

    「3時間後に」「午後に2時間で」のように時刻を数え・選べる言葉もあるときは、長さそのままの値（03:00・02:00）だけ。
    """
    minutes = _to_minutes(value)
    body = kanji_counts_to_ascii(normalize_input_text(text))
    if minutes is None or said_clocks(text):
        return False
    lengths = {int(match.group(1)) * 60 + (30 if match.group(2) else 0) for match in _HOURS_LONG.finditer(body)}
    if _SHIFTS.search(body) or _PART_OF_DAY.search(body):
        return minutes in lengths and minutes < _USUAL_HOURS[0]
    return any((length - minutes) % _HALF_DAY == 0 for length in lengths)


def said_end(text: str | None, constraints: object) -> int | None:
    """「4時までに終わりたい」のように、終わりの時刻だけを条件にしているとき、その時刻（分）。ほかの条件もあれば None。"""
    items = [item for item in constraints if item] if isinstance(constraints, list) else []
    if not items or not any(clock.is_end for clock in said_clocks(text)):
        return None
    limits = [_to_minutes(str(item).partition(":")[2]) for item in items if str(item).startswith(("end_by:", "before:"))]
    return min(limits) if len(limits) == len(items) and None not in limits else None


_CONSTRAINT_TIME = re.compile(r"\d{1,2}:\d{2}")


def settle_constraint(text: str | None, constraint: str, opening: tuple[int, int], known: Collection[int] = ()) -> str:
    """「end_by:03:00」「window:01:00-03:00」の中の時刻も、同じ読みにそろえる。"""
    if ":" not in constraint:
        return constraint
    kind, rest = constraint.split(":", 1)
    return f"{kind}:" + _CONSTRAINT_TIME.sub(lambda match: as_said(text, match.group(0), opening, known) or match.group(0), rest)


def hour_pattern(hour: int) -> str:
    """予約・候補の開始が hour 時のとき、本文でその時を指す数字の書き方。15時は「15」と「3」（「午前3時」は除く）。

    「9時」は 9:00 も 21:00 も指しうるが、呼ぶ側は手元の予約・候補とだけ照らすので、そのどちらかに決まる。
    """
    if hour <= 12:
        return rf"0?{hour}"
    not_morning = "".join(rf"(?<!{word})" for word in ("午前", "午前の", "朝", "朝の"))
    return rf"(?:{hour}|{not_morning}0?{hour - 12})"


def starts_shown(draft: dict | None) -> set[int]:
    """いま見せている候補と、確認している枠の開始（0時からの分）。"""
    draft = draft or {}
    rows = [
        *((draft.get("autopilot_offer") or {}).get("candidates") or []),
        *(draft.get("autopilot_offered_slots") or []),
        draft.get("autopilot_picked_slot"),
    ]
    starts = {_to_minutes(row.get("start")) for row in rows if isinstance(row, dict)}
    return {start for start in starts if start is not None}


async def _opening_minutes(db: AsyncSession, day: date | None) -> tuple[int, int]:
    """その日の（開院, 閉院）の分。日付をまだ聞いていない・休診日のときは、診療する曜日の中でいちばん広い幅。"""
    try:
        if day is not None:
            opens, closes = (await get_business_hours_for_date(db, day)).to_minutes()
            if closes > opens:
                return opens, closes
        weekly = (await db.execute(select(WeeklySchedule).where(WeeklySchedule.is_open.is_(True)))).scalars().all()
        spans = [(_to_minutes(row.open_time), _to_minutes(row.close_time)) for row in weekly]
        spans = [(opens, closes) for opens, closes in spans if opens is not None and closes is not None and closes > opens]
        if spans:
            return min(opens for opens, _ in spans), max(closes for _, closes in spans)
    except Exception as error:
        # 診療時間を引けないときも会話は止めない（確定の直前の検算が最後の守り）
        logger.warning("opening hours lookup failed for %s: %s", day, error)
    return _USUAL_HOURS


async def settle_said_times(
    db: AsyncSession,
    text: str | None,
    parsed: dict,
    *,
    discussed: date | None,
    shown: Collection[int] = (),
    booked: Collection[int] = (),
) -> dict:
    """読み取りの結果の時刻（time・current_time・constraints の中）を、本文の言葉と診療時間でそろえる（正解 CD56）。

    discussed は、この1通に日付が無いときの、いま話している日。診療時間は、時刻を言った日のものを見る。
    shown は見せている候補・確認している枠の開始、booked は変更・取消の話で指しうる、今ある予約の開始。
    """
    if is_only_a_length(text, parsed.get("time")):
        parsed["time"] = None
    clocks = said_clocks(text)
    if not clocks:
        early = _to_minutes(parsed.get("time"))
        body = normalize_input_text(text)
        if early is not None and early < _USUAL_HOURS[0] and not _JAPANESE.search(body) and not _MORNING.search(body):
            # 「half past three」のように数字で書かれていない時刻も、診療時間に合うほうで読む（「始発で」は時刻を言っていない）
            opening = await _opening_minutes(db, _to_date(parsed.get("date")) or discussed)
            parsed["time"] = _to_text(read_clock(SaidClock(early, None), opening, shown))
        return parsed

    ambiguous = needs_opening_hours(text)
    # 元の時刻（current_time）を別に読めているとき、time は動かす先＝今ある予約の時刻とは照らさない
    known = {*shown} if parsed.get("current_time") else {*shown, *booked}

    async def opening_on(value: object) -> tuple[int, int]:
        return await _opening_minutes(db, _to_date(value) or discussed) if ambiguous else _USUAL_HOURS

    opening = await opening_on(parsed.get("date"))
    parsed["time"] = as_said(text, parsed.get("time"), opening, known) or parsed.get("time")
    if isinstance(parsed.get("constraints"), list):
        parsed["constraints"] = [
            settle_constraint(text, item, opening, known) if isinstance(item, str) else item for item in parsed["constraints"]
        ]
    ends = [clock for clock in clocks if clock.is_end]
    said = _to_minutes(parsed.get("time"))
    if said is not None and ends and all(clock.is_end or (clock.minutes - said) % _HALF_DAY for clock in clocks):
        if any((clock.minutes - said) % _HALF_DAY == 0 for clock in ends):
            # 終わりの時刻を開始と読んでいた。開始は決めず、その時刻までに終わる枠を探す
            limits = [item for item in parsed.get("constraints") or [] if isinstance(item, str)]
            if not any(item.startswith(("end_by:", "before:", "window:")) for item in limits):
                limits.append(f"end_by:{parsed['time']}")
            parsed["time"], parsed["constraints"] = None, limits
    if parsed.get("current_time"):
        own_day = opening if parsed.get("current_date") in (None, parsed.get("date")) else await opening_on(parsed["current_date"])
        parsed["current_time"] = as_said(text, parsed["current_time"], own_day, booked) or parsed["current_time"]
    return parsed
