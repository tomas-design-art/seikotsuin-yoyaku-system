"""「来年の4月」「半年後」「夏ごろ」「1年後の今日」のような、日を1つに決めない時期の言い方を、暦の期間にする。

使い道は1つだけ：LINE で受ける期間（booking_horizon.py・正解 D20・CD64）より先の時期を言われたことと、
受ける期間の中でも日が決まっていないことを、AI の読み取りに任せず同じ結果にする。AI は「来年の4月」に
その月の1日や今日を返すことがあり、そのまま使うと、言われていない日の予約になる。

Claude Code が決めたこと：
- 「1月6日」のように月と日がそろった日付（年を言わないもの）は、ここでは読まない（今までの読み方のまま）。
  年を言ったとき（「来年の1月6日」「2028年の1月10日」）は、その年の日付にする。
- 時期の言葉のほかに日付（「1月7日」「明日」など）があれば、日はそちらで決まるので読まない。
- 予約の希望として言っているときだけ読む。理由（「4月に引っ越すので」）、今ある予約を指す言葉（「4月の予約を」を
  変更する・取り消す）、過ぎた時期（「去年の夏」）、その時期にあったこと（「10月に手術した膝」「8月に来た者です」「4月から
  通っている」）、期限（「4月までに予約したい」）、あいさつ（「来月もよろしくお願いします」）は読まない。迷うときも
  読まない。読み落としても、日付が決まらなければ日を聞くだけ、決まれば受ける期間の判定（booking_horizon.py）を必ず通る。
  読みすぎると、受けられる人を断る。
- 「来月も予約します」「1月になったらまた予約します」は、いま確認している枠を取り下げる言葉ではない（SaidPeriod.adds）。
  「はい。来月は空いてますか？」も、「はい」と言われた枠はそのまま取る（SaidPeriod.asks）。
- 過ぎた日は、希望の日にならない。AI が過ぎた日を返したら、次に来る同じ月日（12月に言う「1月5日」）のことにする。
  「12/1に伺った者です」のように過ぎた日の話なら、日付は無いものとして、希望の日を聞く。
"""
from __future__ import annotations

import calendar
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta

from app.utils.normalize import kanji_counts_to_ascii, normalize_input_text


@dataclass(frozen=True)
class SaidPeriod:
    """言われた時期。first〜last（両端を含む）。1日に決まる言い方は first == last。

    counted は「3か月後」「2週間後」のように、数えて出した日か（変更では、今ある予約の日から数えて言うこともある）。
    adds は「来月も」のように、いま話している枠に足して言っているか。asks は「来月は空いてますか」と、空きを聞いているだけか。
    """

    first: date
    last: date
    counted: bool = False
    adds: bool = False
    asks: bool = False

    @property
    def is_one_day(self) -> bool:
        return self.first == self.last


_YEAR = r"(?P<year>来年|翌年|再来年|さ来年|今年|20\d{2}\s*年|(?:令和|R)\s*\d{1,2}\s*年)度?"
_MONTH = r"(?P<month>1[0-2]|0?[1-9])"
_SAME_DAY = r"(?:の(?:今日|本日|同じ日))?"
_AFTER = r"(?:くらい|ぐらい|ほど|以上)?(?:後|先)"
_SEASON_MONTHS = {"春": (3, 5), "夏": (6, 8), "秋": (9, 11), "冬": (12, 2)}
_HOLIDAYS = {"GW": ((4, 29), (5, 5)), "ゴールデンウィーク": ((4, 29), (5, 5)), "お盆": ((8, 13), (8, 16))}


_PAST = re.compile(r"(?:去年|昨年|一昨年|おととし|先月|前回|この前|以前)の?\s*$")
_VAGUE = r"(?:頃|ごろ|くらい|ぐらい|あたり|以降|以後|中|末|初め|はじめ|頭|半ば|上旬|中旬|下旬|前半|後半|の)*"
# 時期を予約の希望として言っている形：そこで文・節が終わる（「来年の4月で」）か、続きに予約の言葉がある
_ENDS_THERE = re.compile(rf"{_VAGUE}\s*(?:第?\d?\s*[月火水木金土日]曜日?)?(?:に|で|は|から|が(?:いい|良い)|も)?\s*(?:です|どう|お願い.*|\d{{1,2}}(?:時|:).*)?\s*(?:$|[、,。!?！？\n])")
_OR_ANOTHER = re.compile(rf"{_VAGUE}\s*(?:か|や|~|〜|、|,)\s*(?:再?来月|(?:1[0-2]|[1-9])\s*月)")  # 「3月か4月で」
_WISHES = re.compile(r"予約|お願い|希望|取(?:り|れ|って)|入れ|空[いき]|行(?:き|け|こ)|伺|通い|来(?:たい|ら)|いい|良い|よい|できま|可能|大丈夫|変更|変え|ずら|移|動か|受け|診て|\d時|ください|下さい|もら[えい]|いただ|頂|延期|延ば|伸ば|頼[みめ]|いけ(?!な)|来れ")
_REASON = re.compile(r"ので|から(?:[、,。]|$)|ため(?:[、,に。]|$)|けど|けれど|んで[、,]")
_AGAIN = r"(?:(?:また|どうぞ|引き続き|ぜひ|是非|何卒|なにとぞ|変わらず)[、,\s]*)"
_GREETS = re.compile(rf"{_VAGUE}\s*(?:(?:も|は)[、,\s]*{_AGAIN}*|に?[、,\s]*{_AGAIN}+)(?:よろし|宜し)く")
_ADDS = re.compile(rf"{_VAGUE}\s*(?:分?も|にも|(?:に|は)?(?:入ったら|なったら)?[、,\s]*(?:また(?!は)|次の|別の|もう[1一]))")
_ASKS_OPENING = re.compile(rf"{_VAGUE}\s*(?:は|って|だと|に|で)?[^、。,.!?！？\n]{{0,6}}?(?:空[いき]|あい?て|あき)[^、。,.!?！？\n]{{0,8}}?(?:か|[?？])")
_HOLDS_BACK = re.compile(r"でも|けど|けれど|やっぱ|やはり|その前")
# 「4月までに」は期限。「4月まで延期したい」は、動かす先
_BY_THEN = re.compile(rf"{_VAGUE}\s*まで(?!\s*(?:延|伸|のば|ずら|待))")
# 時期のうしろの、頼む言葉（言い切った過去の形は含めない）。ここまでの間に、あったことの言葉があれば、その時期の話
_ASKS = re.compile(
    r"たい(?!し)|ください|下さい|お願い(?!し(?:た|て(?:い|お|ま)))|希望(?!し(?:た|て))|でき|空[いき]|いい|良い|よい|可能|大丈夫|ほしい|欲しい"
    r"|もらえ|いただけ|頂け|くれ|どう|予約(?!し(?:た|て)|を?(?:取っ|入れ[たて]))"
)
_HAPPENED = re.compile(
    r"(?<!ま)た(?![いくらりめちつぶだしすま]|の[みし])|(?<!な)んだ(?![けいらりよ])|くて|生まれ|産まれ|以来|(?<!なっ)(?<!入っ)てから"
    r"|て(?:い)?(?:る|ます)(?!日|時|曜|ところ|枠)"
)
# 年を言わない月のうしろの「から」「の」は、予約の日の言い方が続くときだけ希望と読む（「10月から腰痛で」「8月の事故で」は違う）
_SOMETHING_THEN = re.compile(
    r"\s*(?:から(?!\s*(?:また|(?:毎?週|月)\d?)?(?:\d回|通|予約|ご予約|お願|行|伺|で|空|に|の|[、,。]|$))"
    r"|の(?!\s*(?:ご?予約|分|\S{0,2}連休|第|どこ|空|いつ|施術|整体|時間|ご?都合|早|遅|\d|[月火水木金土日平週休祝上中下初前後半頭末始終朝昼夕夜午])))"
)
_NAMES_OWN_BOOKING = re.compile(
    rf"{_VAGUE}\s*(?:(?:に(?:入れ|取っ|予約し)て\S{{0,4}}|の)?\s*(?:ご)?予約(?!し|を?(?:お願い|取|とり|希望|入れ|した))"
    r"|分(?!を?(?:予約|お願い|取|とり|希望|入れ)))"
)
_SENTENCE_END = re.compile(r"[、,。!?！？\n]")
_ANOTHER_DATE = re.compile(
    r"\d{1,2}\s*[月/]\s*\d{1,2}|(?<!\d)\d{1,2}\s*日(?!間|後|先|中)|今日|本日|明日|あした|あす(?!か)|明後日|あさって|今週|来週|再来週|今夜|今晩|今月|今から|これから"
)
_WEEKDAY = re.compile(r"[月火水木金土日]曜")
_WEEKDAYS = "月火水木金土日"
# 「1985年4月10日」「2026/4/1」のように年まで言った日付・「生年月日は4月10日」は、次に来るその日のことではない
_FIXED_DAY = re.compile(r"(?:年\s*の?|\d{4}\s*[/.\-]|(?:生年月日|誕生日)\S{0,3})\s*$")
_BARE_COMMA = re.compile(rf"{_VAGUE}\s*[、,]")


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def _year(words: str | None, today: date) -> int | None:
    """「来年」「2028年」「令和9年」を西暦の年に。言っていなければ None。"""
    if not words:
        return None
    relative = {"今年": 0, "来年": 1, "翌年": 1, "再来年": 2, "さ来年": 2}.get(words)
    if relative is not None:
        return today.year + relative
    number = int(re.sub(r"\D", "", words))
    return number if number >= 2000 else 2018 + number  # 和暦は読み方の窓口だけ（令和1年＝2019年）


def _one_day(day: date, *, counted: bool = False) -> SaidPeriod:
    return SaidPeriod(day, day, counted)


def _month_and_day(match: re.Match[str], today: date) -> SaidPeriod | None:
    year = _year(match["year"], today)
    # 年を言っていない「1月6日」は、今までの読み方のまま（ここでは決めない）
    return _one_day(date(year, int(match["month"]), int(match["day"]))) if year else None


def _month(match: re.Match[str], today: date) -> SaidPeriod | None:
    year, month = _year(match["year"], today), int(match["month"])
    if year is None and month == today.month:
        return None
    year = year or today.year + (1 if month < today.month else 0)
    return SaidPeriod(date(year, month, 1), _month_end(year, month))


def _some_months(match: re.Match[str], today: date) -> SaidPeriod | None:
    """「1〜2月」「3、4月」「2月から3月」「1月2月」。"""
    first, last = int(match["month"]), int(match["until"])
    if last <= first or first == today.month:
        return None
    year = _year(match["year"], today) or today.year + (1 if first < today.month else 0)
    return SaidPeriod(date(year, first, 1), _month_end(year, last))


def _next_month(match: re.Match[str], today: date) -> SaidPeriod:
    first = _add_months(today.replace(day=1), 1 if match[0] == "来月" else 2)
    return SaidPeriod(first, _month_end(first.year, first.month))


def _coming(match: re.Match[str], today: date, first: tuple[int, int], last: tuple[int, int]) -> SaidPeriod | None:
    """毎年来る時期（夏・お盆）の、言われた年の分。年を言っていなければ、これから来る分（いまその時期なら None）。"""
    said = _year(match["year"], today)
    for year in (said,) if said else (today.year, today.year + 1):
        ends_in = year + (1 if last < first else 0)
        span = SaidPeriod(date(year, *first), min(date(ends_in, last[0], last[1]), _month_end(ends_in, last[0])))
        if said or span.last >= today:
            return span if said or span.first > today else None
    return None


def _season(match: re.Match[str], today: date) -> SaidPeriod | None:
    begins, ends = _SEASON_MONTHS[match["season"]]
    return _coming(match, today, (begins, 1), (ends, 28 if ends == 2 else _month_end(today.year, ends).day))


def _whole_year(match: re.Match[str], today: date) -> SaidPeriod | None:
    year = _year(match["year"], today)
    return SaidPeriod(date(year, 1, 1), date(year, 12, 31)) if year and year > today.year else None


# 言い方と、その期間の出し方。上から順に当て、当たった所は下の言い方では見ない
_KINDS: tuple[tuple[re.Pattern[str], Callable[[re.Match[str], date], SaidPeriod | None]], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), span)
    for pattern, span in (
        (rf"(?:{_YEAR}\s*の?\s*)?{_MONTH}\s*(?:月\s*(?=\d{{1,2}}\s*日(?!間|後))|/\s*(?=\d{{1,2}}(?![\d/])))(?P<day>\d{{1,2}})\s*日?", _month_and_day),
        (rf"(?P<n>\d{{1,2}})\s*年{_AFTER}{_SAME_DAY}", lambda m, today: _one_day(_add_months(today, int(m["n"]) * 12), counted=True)),
        (rf"半年{_AFTER}{_SAME_DAY}", lambda _m, today: _one_day(_add_months(today, 6), counted=True)),
        (rf"(?P<n>\d{{1,2}})\s*[かカヶケヵ箇個]月{_AFTER}{_SAME_DAY}", lambda m, today: _one_day(_add_months(today, int(m["n"])), counted=True)),
        (rf"(?P<n>\d{{1,2}})\s*週間{_AFTER}", lambda m, today: _one_day(today + timedelta(weeks=int(m["n"])), counted=True)),
        (rf"(?P<n>\d{{1,3}})\s*日{_AFTER}", lambda m, today: _one_day(today + timedelta(days=int(m["n"])), counted=True)),
        (rf"{_YEAR}の(?:今日|本日|同じ日)", lambda m, today: _one_day(_add_months(today, 12 * (_year(m["year"], today) - today.year)))),
        (
            rf"(?:{_YEAR}\s*の?\s*)?(?<![\d第/]){_MONTH}\s*(?:月\s*(?:[~〜\-、,・]|から|か|と)?|[~〜\-、,・]|から|か)\s*(?P<until>1[0-2]|[1-9])\s*月(?!曜|\s*\d)",
            _some_months,
        ),
        # 「第1月曜」「1/5月曜」の「月」は、月の名前ではない
        (rf"(?:{_YEAR}\s*の?\s*)?(?<![\d第/]){_MONTH}\s*月(?!曜)", _month),
        (r"再来月|さ来月|来月", _next_month),
        (
            rf"(?:{_YEAR}\s*の?\s*)?(?P<season>[春夏秋冬])(?=頃|ごろ|くらい|ぐらい|あたり|以降|に|で(?!す)|の(?:ご?予約|間))",
            _season,
        ),
        (rf"(?:{_YEAR}\s*の?\s*)?(?P<holidays>GW|ゴールデンウィーク|お盆)", lambda m, today: _coming(m, today, *_HOLIDAYS[m["holidays"].upper()])),
        (_YEAR + r"(?!度|も)", _whole_year),  # 「来年もよろしくお願いします」は挨拶
    )
)


def _tells_what_happened(clause: str, rest: str) -> bool:
    """時期のうしろが、その時期にあったこと・続いていることの話か（「10月に手術した膝を診てほしい」）。

    頼む言葉より前だけを見る（「来月、前に言った時間でお願いします」のような、うしろの話は見ない）。
    「10月、膝を手術しました」のように読点だけで切れていれば、文の終わりまで見る。
    """
    story = re.split(r"[。!?！？\n]", rest)[0] if _BARE_COMMA.match(rest) else clause
    asks = _ASKS.search(story)
    return bool(_HAPPENED.search(story[: asks.start()] if asks else story))


def _is_a_deadline(match: re.Match[str], rest: str) -> bool:
    """「4月までに」。「2月から3月までの間で」は、来たい時期の幅。"""
    return bool(_BY_THEN.match(rest)) and not match.groupdict().get("until")


def _is_a_wish(body: str, match: re.Match[str], *, names_own_booking: bool) -> bool:
    if _PAST.search(body[: match.start()]):
        return False
    rest = body[match.end():]
    end = _SENTENCE_END.search(rest)
    clause = rest[: end.end()] if end else rest
    if _REASON.search(clause) or _GREETS.match(rest) or _is_a_deadline(match, rest):
        return False
    if _tells_what_happened(clause, rest):
        return False
    said_year = match.groupdict().get("year")
    if match.groupdict().get("month") and not said_year and _SOMETHING_THEN.match(rest):
        return False
    if names_own_booking and _NAMES_OWN_BOOKING.match(rest):
        return False
    return bool(_ENDS_THERE.match(rest) or _OR_ANOTHER.match(rest) or _WISHES.search(clause))


def _said_spans(body: str, today: date, *, names_own_booking: bool) -> tuple[list[SaidPeriod], list[SaidPeriod], str]:
    """希望の時期・期限（「4月までに」）の時期・時期の言葉を除いた残りの文。"""
    spans: list[SaidPeriod] = []
    deadlines: list[SaidPeriod] = []
    rest = body  # 読んだ言葉を空白にした残り（長さは同じ）
    for pattern, span_of in _KINDS:
        for match in list(pattern.finditer(rest)):
            try:
                span = span_of(match, today)
            except (ValueError, OverflowError):  # 2月30日・9999年など、暦に無い日付
                return [], [], body
            if span is None:
                continue
            rest = rest[: match.start()] + " " * len(match[0]) + rest[match.end():]
            # 過ぎた時期（「2015年4月10日生まれ」）は、希望の日にならない
            after = body[match.end():]
            if span.last >= today and _is_a_wish(body, match, names_own_booking=names_own_booking):
                asks = bool(_ASKS_OPENING.match(after)) and not _HOLDS_BACK.search(body[: match.start()])
                spans.append(replace(span, adds=bool(_ADDS.match(after)), asks=asks))
            elif _is_a_deadline(match, after):
                deadlines.append(span)
    return spans, deadlines, rest


def said_period(text: str | None, today: date, *, names_own_booking: bool = False) -> SaidPeriod | None:
    """予約の希望として言われた時期。言っていない・読めない・ほかの日付がある ときは None。

    names_own_booking は、「4月の予約」が今ある予約を指す話（変更）か。
    """
    body = kanji_counts_to_ascii(normalize_input_text(text))
    spans, _deadlines, rest = _said_spans(body, today, names_own_booking=names_own_booking)
    if not spans or _ANOTHER_DATE.search(rest):
        return None
    return SaidPeriod(
        min(span.first for span in spans),
        max(span.last for span in spans),
        any(span.counted for span in spans),
        all(span.adds for span in spans),
        all(span.asks for span in spans),
    )


def _day_to_come(body: str, value: object, today: date, last_day: date, *, names_own_booking: bool) -> object:
    """AI が過ぎた日で返した日付（value）を、次に来る同じ日にする。過ぎた日の話なら None。過ぎていなければそのまま。

    「1月5日」は次の1月5日、「20日」は次の20日、「月曜」は次の月曜。変更の「1/5の予約を」は、元の予約の日。
    受ける期間（last_day まで）の中に来る同じ日ならその日にし、来なければ、動かす先の日ではないので外す。
    """
    try:
        said = date.fromisoformat(str(value)[:10])
    except ValueError:
        return value
    if said >= today:
        return value
    ways: tuple[tuple[str, Callable[[int], date]], ...] = (
        (rf"(?<!\d)0?{said.month}\s*[月/]\s*0?{said.day}(?!\d)\s*日?", lambda times: _add_months(said, 12 * times)),
        (rf"(?<![\d月/])0?{said.day}\s*日(?!間|後|前|以内|目)", lambda times: _add_months(said, times)),
        (rf"{_WEEKDAYS[said.weekday()]}曜日?", lambda times: said + timedelta(weeks=times)),
    )
    for pattern, coming in ways:
        match = re.search(pattern, body)
        if match is None:
            continue
        before, rest = body[: match.start()], body[match.end():]
        end = _SENTENCE_END.search(rest)
        if _FIXED_DAY.search(before) or _PAST.search(before) or _tells_what_happened(rest[: end.end()] if end else rest, rest):
            return None
        times = 1
        while coming(times) < today:
            times += 1
        if names_own_booking and _NAMES_OWN_BOOKING.match(rest) and coming(times) > last_day:
            return None
        return coming(times).isoformat()
    return None


def settle_added_period(parsed: dict) -> dict:
    """確認（はい／いいえ）への返事に添えた「来月も予約します」「4月も来たいです」は、確認中の日の言い直しではない。

    日付を外して、確認への答えだけを残す（日の言い直しと読むと、「はい」と言われた枠を取り下げてしまう）。
    「来月は空いてますか？」は、「はい」と一緒に言われたときだけ同じ扱い。それだけなら、日を選び直している。
    """
    beside = parsed.get("period_adds") or (parsed.get("period_asks") and parsed.get("polarity") == "affirmative")
    if not beside:
        return parsed
    dropped = {"date_undecided", "date_from_period", "period_adds", "period_asks"}
    return {**{key: value for key, value in parsed.items() if key not in dropped}, "date": None}


def settle_said_period(text: str | None, parsed: dict, *, today: date, last_day: date) -> dict:
    """読み取りの結果の日付（date）を、言われた時期とそろえる。

    - 時期がまるごと last_day より先：その時期の最初の日にする（受ける期間の判定が、いつまで受けられるかを伝えて断る）。
      コードが日付を決めたときは date_from_period を付ける（「半年後」「来年の4月」を、日付を言った文として扱うため）。
    - 一部だけ受けられる・日が1つに決まらない：日付を空にし、date_undecided を付ける（何日かを聞く）。
    - 「来月も」のように足して言っているときは period_adds、空きを聞いているだけのときは period_asks を付ける
      （確認への返事なら settle_added_period が見る）。
    - 過ぎた日は、次に来る同じ日にするか、日付を空にする。期限の「4月までに」を4月1日と読んだ日付も空にする。
    取消の話と、空きのほかの質問（「4月の休診日は？」）は変えない。
    """
    if parsed.get("intent") == "cancel":
        return parsed
    is_change = parsed.get("intent") == "change"
    body = kanji_counts_to_ascii(normalize_input_text(text))
    parsed["date"] = _day_to_come(body, parsed.get("date"), today, last_day, names_own_booking=is_change)
    period = said_period(text, today, names_own_booking=is_change)
    if period is None:
        _spans, deadlines, rest = _said_spans(body, today, names_own_booking=is_change)
        day = str(parsed.get("date") or "")[:10]
        if not _ANOTHER_DATE.search(rest) and any(span.first.isoformat() <= day <= span.last.isoformat() for span in deadlines):
            parsed["date"] = None
        return parsed
    if period.adds:
        parsed["period_adds"] = True
    if period.asks:
        parsed["period_asks"] = True
    names_weekday = bool(_WEEKDAY.search(normalize_input_text(text)))
    counted_as_today = period.counted and str(parsed.get("date"))[:10] == today.isoformat() and not names_weekday
    if period.first > last_day or (period.is_one_day and (not period.counted or counted_as_today)):
        # 受けられる日を数えて言った（「2週間後」）ときは AI の日付を使い、「1か月後の今日」を今日と読んだときだけ直す
        parsed["date"] = period.first.isoformat()
        parsed["date_from_period"] = True
        parsed.pop("date_inherited", None)
    elif not period.is_one_day and not names_weekday:
        parsed["date"] = None
        parsed["date_undecided"] = [period.first.isoformat(), period.last.isoformat()]
        parsed.pop("date_inherited", None)
    return parsed


def undecided_away_from(parsed: dict | None, day: date | str | None) -> bool:
    """日の決まらない時期（「来月で」「1月ごろ」）を言われ、いま話している日がその時期の外か。中なら、その日の話が続いている。"""
    span = (parsed or {}).get("date_undecided")
    return bool(span) and not (day and span[0] <= str(day)[:10] <= span[1])
