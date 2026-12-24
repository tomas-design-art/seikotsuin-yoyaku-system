"""LINE自動予約：午前・午後を言わない時刻は、その日の診療時間に合うほうで読む（正解 CD56）を、本物の PostgreSQL で固定する。

決めごと（CD56・D13・D8）：
- 「3時」「明日の3時」は、診療時間に合うほう（15時）と読み、確認には「15:00」と書く。朝の3時と読まない。
- 両方合う言い方（「9時」「10時」）は、今までどおり午前と読む。
- 「午前」「午後」「朝」「夕方」を言っているときは、それに従う。
- 空きの質問への答えにも「15:00」と書く。

AI の読み取りは揺れる（03:00 のことも 15:00 のこともある）。どちらを返しても、最後はプログラムで同じ時刻にする。
「いま」は 2026-12-24(木) 10:15。見るのは予約ボードと会話の状態、確認に出た時刻。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from unittest.mock import patch

import pytest
from sqlalchemy import update

from app.api import line
from app.models.weekly_schedule import WeeklySchedule
from app.services import clock_reading
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _reserve, _setup
from tests.test_line_change_cancel_real_db import _at, _book, _patient, _reservation, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_same_day_lead_real_db import _press_at, _say_at, _state

NOW = datetime(2026, 12, 24, 10, 15, tzinfo=JST)
TOMORROW = date(2026, 12, 25)  # 金
SATURDAY = date(2026, 12, 26)
SUNDAY = date(2026, 12, 27)

BOOK = {"intent": "new", "menu_name": "マッスルセラピー", "practitioner": "時田", "duration_minutes": 40}


async def _start(sessions, ids):
    """診療時間は本番と同じ形（平日 9〜20時・土日 9〜19時）。12/1 に来院歴が1件ある。"""
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    async with sessions() as db:
        await db.execute(update(WeeklySchedule).values(close_time="20:00"))
        await db.execute(update(WeeklySchedule).where(WeeklySchedule.day_of_week.in_([0, 6])).values(close_time="19:00"))
        await db.commit()
    await _reserve(sessions, patient_id, ids["tokita"], date(2026, 12, 1), "10:00", 60, menus["muscle"], menus["self_pay_color"])
    return uid, patient_id, menus


async def _say(sessions, uid, text, parse):
    sent, _ = await _say_at(sessions, uid, NOW, text, parse)
    return _text(sent), await _state(sessions, uid), sent


def _confirmed_start(state: dict) -> str:
    draft = state["draft"] or {}
    iso = draft.get("autopilot_change_start_time_iso") or draft.get("start_time_iso")
    if iso:
        return datetime.fromisoformat(iso).astimezone(JST).strftime("%Y-%m-%d %H:%M")
    return f"{draft.get('date')} {draft.get('time')}"


# ─── 本文の時刻の読み（9〜20時の日） ───


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("3日の3時", ["15:00"]), ("12月3日3時", ["15:00"]), ("9時から3時の間", ["09:00", "15:00"]),
        ("午前10時か3時", ["10:00", "15:00"]), ("午後2時か3時", ["14:00", "15:00"]), ("午後8時から9時", ["20:00", "21:00"]),
        ("お昼の1時", ["13:00"]), ("昼の11時", ["11:00"]), ("朝の8時", ["08:00"]), ("夜の8時", ["20:00"]),
        ("2、3時ごろ", ["14:00", "15:00"]), ("2〜3時", ["14:00", "15:00"]), ("三時半", ["15:30"]), ("十五時", ["15:00"]),
        ("3時の10分前", ["15:00"]), ("3時10分前", ["14:50"]), ("2時間、3時から", ["15:00"]), ("３：３０", ["15:30"]),
        ("PM3時", ["15:00"]), ("AM10時", ["10:00"]), ("PM9時", ["21:00"]), ("10am、3時", ["10:00", "15:00"]),
        ("from 3 to 5 pm", ["15:00", "17:00"]), ("around 30 minutes", []), ("下午3点", ["15:00"]), ("気になる所が3点あります", []),
        ("3日で", []), ("2、3日中に", []), ("12/3で", []), ("30分で", []), ("3時間で", []), ("1、2時間で", []), ("24時間営業", []),
        ("3番でお願いします", []), ("3人で行きます", []), ("午後でお願いします", []), ("何時なら空いてますか", []),
    ],
)
def test_the_times_in_a_message(said, expected):
    read = [clock_reading.read_clock(clock, (9 * 60, 20 * 60)) for clock in clock_reading.said_clocks(said)]
    assert [f"{value // 60:02d}:{value % 60:02d}" for value in read] == expected


# ─── 新しい予約：AI がどちらで返しても同じ ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "read_as", "day", "expected"),
    [
        ("明日の3時からマッスルセラピー40分", ["03:00", "15:00"], TOMORROW, "15:00"),
        ("明日3時半でお願いします", ["03:30", "15:30"], TOMORROW, "15:30"),
        ("明日の1時からお願いします", ["01:00", "13:00"], TOMORROW, "13:00"),
        ("明日の2時15分でお願いします", ["02:15", "14:15"], TOMORROW, "14:15"),
        ("明日の3:30でお願いします", ["03:30", "15:30"], TOMORROW, "15:30"),
        ("明日の三時でお願いします", ["03:00", "15:00"], TOMORROW, "15:00"),
        ("明日の12時でお願いします", ["12:00"], TOMORROW, "12:00"),
        # 両方合う言い方は、今までどおり午前
        ("明日の9時でお願いします", ["09:00"], TOMORROW, "09:00"),
        ("明日の10時でお願いします", ["10:00"], TOMORROW, "10:00"),
        ("明日の11時半でお願いします", ["11:30"], TOMORROW, "11:30"),
        # 午前・午後を言っている
        ("明日の午後3時でお願いします", ["03:00", "15:00"], TOMORROW, "15:00"),
        ("明日の夕方5時でお願いします", ["05:00", "17:00"], TOMORROW, "17:00"),
        ("明日の夜7時でお願いします", ["07:00", "19:00"], TOMORROW, "19:00"),
        ("明日の朝9時でお願いします", ["09:00"], TOMORROW, "09:00"),
        ("明日の15時でお願いします", ["15:00"], TOMORROW, "15:00"),
        # 土日は 9〜19時
        ("土曜日の5時でお願いします", ["05:00", "17:00"], SATURDAY, "17:00"),
        ("日曜の3時でお願いします", ["03:00", "15:00"], SUNDAY, "15:00"),
        # 理由の中の「午前中」は、希望の時刻の午前・午後ではない
        ("午前中は仕事なので、明日の3時でお願いします", ["03:00", "15:00"], TOMORROW, "15:00"),
        # 日付の数字を時刻と読まない
        ("12月25日の3時でお願いします", ["03:00", "15:00"], TOMORROW, "15:00"),
        # 英語
        ("Tomorrow at 3 please", ["03:00", "15:00"], TOMORROW, "15:00"),
        ("3 o'clock tomorrow, please", ["03:00", "15:00"], TOMORROW, "15:00"),
        ("Tomorrow at 3 pm please", ["15:00", "03:00"], TOMORROW, "15:00"),
        ("Tomorrow at 10 am please", ["10:00"], TOMORROW, "10:00"),
    ],
)
async def test_a_time_without_am_or_pm_is_read_by_the_opening_hours(said, read_as, day, expected):
    for value in read_as:
        async with clinic() as (sessions, ids):
            uid, _patient_id, _ = await _start(sessions, ids)
            text, state, _sent = await _say(sessions, uid, said, {**BOOK, "date": day.isoformat(), "time": value})
        assert state["mode"] == "autopilot_booking_confirm", (value, text)
        assert f"{expected}〜" in text, (value, text)
        assert state["draft"].get("time") == expected, (value, state["draft"])


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["03:00"])
async def test_three_in_the_morning_said_aloud_is_not_turned_into_the_afternoon(value):
    """「午前3時」と言っているときは、そのまま（診療時間の外）。15:00 の確認にしない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _sent = await _say(sessions, uid, "明日の午前3時でお願いします", {**BOOK, "date": TOMORROW.isoformat(), "time": value})
    assert state["mode"] != "autopilot_booking_confirm", text
    assert state["draft"].get("time") != "15:00"


@pytest.mark.asyncio
async def test_yes_books_the_afternoon():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        _t, _s, sent = await _say(sessions, uid, "明日の3時で、時田先生に40分お願いします", {**BOOK, "date": TOMORROW.isoformat(), "time": "03:00"})
        await _press_at(sessions, uid, NOW, sent, "はい")
        from tests.test_line_menu_real_db import _reservations

        booked = [r.start_time.astimezone(JST) for r in await _reservations(sessions, patient_id) if r.start_time > NOW]
    assert booked == [_at(TOMORROW, "15:00")]


# ─── 時刻だけの返事・日付の無い時刻 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["03:00", "15:00"])
async def test_a_bare_time_after_the_day_and_a_time_without_a_day(value):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(sessions, uid, "3時にマッスルセラピー40分お願いします", {**BOOK, "date": None, "time": value})
        assert state["draft"].get("time") == "15:00", (text, state["draft"])
        assert "3:00" not in text.replace("13:00", "").replace("23:00", ""), text
        text, state, _ = await _say(sessions, uid, "日曜で", {"intent": "new", "date": SUNDAY.isoformat()})
        assert state["mode"] == "autopilot_booking_confirm" and "15:00〜" in text, text
        # 確認の途中で時刻だけ言い直す
        text, state, _ = await _say(sessions, uid, "やっぱり4時でお願いします", {"intent": "new", "time": "04:00" if value == "03:00" else "16:00"})
        assert state["mode"] == "autopilot_booking_confirm" and "16:00〜" in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["07:00", "19:00"])
async def test_a_time_among_the_shown_candidates_is_that_candidate(value):
    """候補に 19:00 が出ているときの「7時で」。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        for who in ("tokita", "ueda"):  # 18:55 までは一日ふさがっている＝候補は 19:00 以降だけ
            await _book(sessions, None, ids[who], TOMORROW, "09:00", 600)
        text, state, _ = await _say(sessions, uid, "明日の夕方以降でマッスルセラピー40分", {
            **BOOK, "date": TOMORROW.isoformat(), "constraints": ["after:17:00"],
        })
        assert state["mode"] == "adjusting" and "19:00" in text, text
        text, state, _ = await _say(sessions, uid, "7時でお願いします", {"intent": "new", "time": value})
    assert state["mode"] in {"autopilot_slot_confirm", "autopilot_booking_confirm"}, text
    assert "19:00〜" in text, text


# ─── 時刻ではない数字・範囲の言い方 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", ["01:00", "13:00", None])
async def test_an_hour_long_is_not_one_oclock(read_as):
    """「1時間で」は長さ。1時（13時）と読まない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(sessions, uid, "明日、マッスルセラピーを1時間でお願いします", {
            **BOOK, "date": TOMORROW.isoformat(), "duration_minutes": 60, "time": read_as,
        })
    assert state["mode"] == "adjusting", (state["mode"], text)
    assert not state["draft"].get("time"), state["draft"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", ["end_by:03:00", "end_by:15:00"])
async def test_done_by_three_is_three_in_the_afternoon(bound):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(sessions, uid, "明日、3時までに終わるようにお願いします", {
            **BOOK, "date": TOMORROW.isoformat(), "constraints": [bound],
        })
        rows = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    assert state["mode"] == "adjusting" and rows, (state["mode"], text)
    assert all("09:00" <= row["start_time"][:5] and row["end_time"][:5] <= "15:00" for row in rows), rows


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", ["after:03:00", "after:15:00"])
async def test_from_three_on_is_three_in_the_afternoon(bound):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(sessions, uid, "明日の3時以降で空いていればお願いします", {
            **BOOK, "date": TOMORROW.isoformat(), "constraints": [bound],
        })
        rows = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    assert state["mode"] == "adjusting" and rows, (state["mode"], text)
    assert all(row["start_time"][:5] >= "15:00" for row in rows), rows


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", ["02:00", "14:00", "03:00", "15:00"])
async def test_two_or_three_oclock_is_the_afternoon(read_as):
    """「2、3時ごろ」。14時か15時のあたり。朝の2時・3時にしない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(sessions, uid, "明日の2、3時ごろでお願いします", {**BOOK, "date": TOMORROW.isoformat(), "time": read_as})
        rows = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    starts = [row["start_time"][:5] for row in rows] or [str(state["draft"].get("time"))]
    assert all("13:00" <= start <= "16:00" for start in starts), (text, starts)


@pytest.mark.asyncio
async def test_a_time_of_day_with_a_length_or_a_limit_still_shows_candidates():
    """「午後に1時間」「午後で、6時までに終わる」。言ったのは時間帯だけなので、候補を出す（D3）。"""
    for said, more in (
        ("明日の午後に1時間でお願いします", {"duration_minutes": 60, "time": "13:00"}),
        ("明日の午後で、6時までに終わるようにお願いします", {"constraints": ["window:12:00-06:00"]}),
        ("明日の午後で、6時までに終わるようにお願いします", {"time": "14:00", "constraints": ["end_by:06:00"]}),
        ("明日の午後、3時以降でお願いします", {"constraints": ["after:03:00"]}),
    ):
        async with clinic() as (sessions, ids):
            uid, _patient_id, _ = await _start(sessions, ids)
            text, state, _ = await _say(sessions, uid, said, {**BOOK, "date": TOMORROW.isoformat(), **more})
            rows = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
        assert state["mode"] == "adjusting" and rows, (said, state["mode"], text)
        assert all(row["start"] >= ("15:00" if "以降" in said else "12:00") for row in rows), (said, more, rows)
        if "6時" in said:
            assert all(row["end"] <= "18:00" for row in rows), rows


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["03:00", "15:00"])
async def test_the_answer_about_an_opening_is_written_in_24_hours(value):
    """空きの質問。返事の事実（返事を書く AI に渡すもの）が 15:00 になっている。"""
    given: list[tuple[str, dict]] = []
    real = line._compose_autopilot_reply

    async def spy(scene, context, *args, **kwargs):
        given.append((scene, context))
        return await real(scene, context, *args, **kwargs)

    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        with patch("app.api.line._compose_autopilot_reply", new=spy):
            text, _state_, _ = await _say(sessions, uid, "明日の3時は空いてますか？", {
                "intent": "question", "date": TOMORROW.isoformat(), "time": value, "has_reservation_intent": False,
            })
    facts = next(context for scene, context in given if scene == "answer_question")
    assert (facts["asked_start"], facts["asked_start_is_open"]) == ("15:00", True), facts
    assert "15:00" in [row["start"] for row in facts["available_candidates"]], facts
    assert "03:00" not in text + json.dumps(facts, ensure_ascii=False, default=str), facts


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["03:00", "15:00"])
async def test_an_opening_asked_as_a_wish_is_confirmed_in_24_hours(value):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(sessions, uid, "明日の3時は空いてますか？", {"intent": "new", "date": TOMORROW.isoformat(), "time": value})
    assert "15:00" in text and "03:00" not in text, text


@pytest.mark.asyncio
async def test_an_asked_time_that_is_taken_is_not_called_open():
    given: list[dict] = []
    real = line._compose_autopilot_reply

    async def spy(scene, context, *args, **kwargs):
        given.append(context)
        return await real(scene, context, *args, **kwargs)

    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        for who in ("tokita", "ueda"):
            await _book(sessions, None, ids[who], TOMORROW, "15:30")
        with patch("app.api.line._compose_autopilot_reply", new=spy):
            await _say(sessions, uid, "明日の3時は空いてますか？", {"intent": "question", "date": TOMORROW.isoformat(), "time": "03:00"})
    facts = next(context for context in given if "asked_start" in context)
    assert (facts["asked_start"], facts["asked_start_is_open"]) == ("15:00", False), facts


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["03:00", "15:00"])
async def test_an_opening_asked_in_the_middle_of_a_booking_is_answered_for_that_time(value):
    """予約の途中（候補を見せる前）の「明日の3時は空いてますか？」。朝の枠ではなく、聞かれた時刻とその前後を出す（A35・CD42・CD56）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        await _say(sessions, uid, "マッスルセラピー40分で予約したいです", BOOK)
        assert (await _state(sessions, uid))["mode"] == "waiting_datetime"
        text, state, _ = await _say(sessions, uid, "明日の3時は空いてますか？", {
            "intent": "question", "date": TOMORROW.isoformat(), "time": value, "has_reservation_intent": False,
        })
        rows = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    assert "15:00" in text and "03:00" not in text, text
    assert not rows or rows[0]["start"] == "15:00", (text, rows)


@pytest.mark.asyncio
async def test_twenty_four_oclock_does_not_break_the_answer():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, _state_, _ = await _say(sessions, uid, "明日の24時は空いてますか？", {
            "intent": "question", "date": TOMORROW.isoformat(), "time": "24:00", "has_reservation_intent": False,
        })
    assert text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "more", "earliest", "latest_end"),
    [
        ("明日の午前中で、10時以降でお願いします", {"time": "10:00", "constraints": ["after:10:00"]}, "10:00", "12:00"),
        ("明日の夕方で、7時までに終わるようにお願いします", {"time": "17:00", "constraints": ["end_by:07:00"]}, "16:00", "19:00"),
    ],
)
async def test_a_limit_does_not_drop_the_time_of_day(said, more, earliest, latest_end):
    """片側の時刻だけを言われたとき、言われていない側は、言われた時間帯のまま（D3・D10）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(sessions, uid, said, {**BOOK, "date": TOMORROW.isoformat(), **more})
        rows = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    assert state["mode"] == "adjusting" and rows, (state["mode"], text)
    assert all(earliest <= row["start"] and row["end"] <= latest_end for row in rows), rows


# ─── 今ある予約を言い当てる ───


CHANGE_READ_AS = [("03:00", "05:00"), ("15:00", "17:00"), ("03:00", "17:00"), (None, "05:00")]


def _change_parse(now_at, to) -> dict:
    parse = {"intent": "change", "date": TOMORROW.isoformat(), "time": to, "current_date": TOMORROW.isoformat()}
    return {**parse, "current_time": now_at} if now_at else parse


@pytest.mark.asyncio
@pytest.mark.parametrize(("now_at", "to"), CHANGE_READ_AS)
async def test_the_three_oclock_booking_is_moved_to_five(now_at, to):
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        own = await _book(sessions, patient_id, ids["tokita"], TOMORROW, "15:00")
        text, state, sent = await _say(sessions, uid, "明日の3時の予約を5時に変更したいです", _change_parse(now_at, to))
        assert state["mode"] == "autopilot_change_confirm", text
        assert _confirmed_start(state) == "2026-12-25 17:00", text
        await _press_at(sessions, uid, NOW, sent, "はい")
        assert (await _reservation(sessions, own)).start_time.astimezone(JST) == _at(TOMORROW, "17:00")


@pytest.mark.asyncio
@pytest.mark.parametrize(("now_at", "to"), CHANGE_READ_AS)
async def test_the_wish_is_kept_as_the_afternoon_until_the_booking_is_chosen(now_at, to):
    """予約が2件のときは一覧で選んでもらう（X1）。動かす先の「5時」は 17:00 として覚え、「3時の予約です」で選べる。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _book(sessions, patient_id, ids["tokita"], TOMORROW, "10:00")
        own = await _book(sessions, patient_id, ids["tokita"], TOMORROW, "15:00")
        text, state, sent = await _say(sessions, uid, "明日の3時の予約を5時に変更したいです", _change_parse(now_at, to))
        if state["mode"] == "autopilot_change_select":
            text, state, sent = await _say(sessions, uid, "3時の予約です", {"intent": "other", "time": now_at})
        assert state["mode"] == "autopilot_change_confirm", (state["mode"], text)
        assert state["draft"]["autopilot_change_reservation_id"] == own
        assert _confirmed_start(state) == "2026-12-25 17:00", text
        await _press_at(sessions, uid, NOW, sent, "はい")
        assert (await _reservation(sessions, own)).start_time.astimezone(JST) == _at(TOMORROW, "17:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["何も話していない", "新しい予約の確認中", "変更の日時を聞いたあと", "取消の一覧のあと"])
@pytest.mark.parametrize("value", ["03:00", "15:00", None])
async def test_the_three_oclock_booking_is_cancelled_like_the_fifteen_oclock_one(before, value):
    """2件あるうちの「3時の予約をキャンセル」。どの場面でも「15時の予約をキャンセル」と同じに進む（AI の返した値にもよらない）。"""
    seen = []
    for said, read_as in (("15時の予約をキャンセルしたいです", value and "15:00"), ("3時の予約をキャンセルしたいです", value)):
        async with clinic() as (sessions, ids):
            uid, patient_id, _ = await _start(sessions, ids)
            await _book(sessions, patient_id, ids["tokita"], TOMORROW, "10:00")
            await _book(sessions, patient_id, ids["tokita"], SATURDAY, "15:00")
            if before == "新しい予約の確認中":
                await _say(sessions, uid, "日曜の11時からマッスルセラピー40分", {**BOOK, "date": SUNDAY.isoformat(), "time": "11:00"})
            elif before == "変更の日時を聞いたあと":
                await _say(sessions, uid, "予約を変更したいです", {"intent": "change"})
                await _say(sessions, uid, "12/25の予約です", {"intent": "other", "date": TOMORROW.isoformat()})
            elif before == "取消の一覧のあと":
                await _say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
            text, state, _ = await _say(sessions, uid, said, {"intent": "cancel", "time": read_as})
            seen.append((state["mode"], text))
            if before == "取消の一覧のあと":
                assert state["mode"] == "autopilot_cancel_confirm" and "15:00" in text and "10:00" not in text, text
    assert seen[0] == seen[1]


@pytest.mark.asyncio
async def test_which_one_is_answered_with_the_time_in_12_hours():
    """「どのご予約でしょうか」と聞いたあとの「3時の方です」。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _book(sessions, patient_id, ids["tokita"], TOMORROW, "10:00")
        own = await _book(sessions, patient_id, ids["tokita"], TOMORROW, "15:00")
        text, state, _ = await _say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        assert state["mode"] == "autopilot_cancel_select", text
        text, state, sent = await _say(sessions, uid, "3時の方です", {"intent": "other", "time": "03:00"})
        assert state["mode"] == "autopilot_cancel_confirm" and "15:00" in text, text
        await _press_at(sessions, uid, NOW, sent, "はい")
        assert (await _reservation(sessions, own)).status == "CANCELLED"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["08:00", "20:00", None])
async def test_a_booking_before_opening_is_found_by_its_own_time(value):
    """スタッフが開院前の 8:00 に入れた予約。「8時の予約」は、診療時間より、今ある予約の時刻に合う読みを優先する。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _book(sessions, patient_id, ids["tokita"], SATURDAY, "15:00")
        own = await _book(sessions, patient_id, ids["tokita"], TOMORROW, "08:00")
        await _say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        text, state, sent = await _say(sessions, uid, "8時の予約をキャンセルしたいです", {"intent": "cancel", "time": value})
        assert state["mode"] == "autopilot_cancel_confirm" and "08:00" in text.replace(" 8:00", " 08:00"), text
        await _press_at(sessions, uid, NOW, sent, "はい")
        assert (await _reservation(sessions, own)).status == "CANCELLED"


@pytest.mark.asyncio
async def test_in_the_middle_of_a_change_a_bare_three_is_the_afternoon():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        own = await _book(sessions, patient_id, ids["tokita"], TOMORROW, "10:00")
        text, state, _ = await _say(sessions, uid, "予約の時間を変更したいです", {"intent": "change"})
        assert state["mode"] == "autopilot_change_datetime", text
        text, state, _ = await _say(sessions, uid, "3時でお願いします", {"intent": "change", "time": "03:00"})
        assert state["mode"] == "autopilot_change_confirm", text
        assert _confirmed_start(state) == "2026-12-25 15:00", text
        text, state, sent = await _say(sessions, uid, "やっぱり4時半で", {"intent": "change", "time": "04:30"})
        assert state["mode"] == "autopilot_change_confirm", text
        assert _confirmed_start(state) == "2026-12-25 16:30", text
        await _press_at(sessions, uid, NOW, sent, "はい")
        assert (await _reservation(sessions, own)).start_time.astimezone(JST) == _at(TOMORROW, "16:30")


@pytest.mark.asyncio
async def test_the_time_is_kept_as_the_afternoon_when_the_day_is_closed():
    """休診日の「3時」。その日は承れないと伝え、時刻は 15:00 として覚えておく（CD82）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        async with sessions() as db:
            await db.execute(update(WeeklySchedule).where(WeeklySchedule.day_of_week == 5).values(is_open=False))
            await db.commit()
        text, state, _ = await _say(sessions, uid, "明日の3時でお願いします", {**BOOK, "date": TOMORROW.isoformat(), "time": "03:00"})
        assert state["mode"] == "waiting_datetime", text
        text, state, _ = await _say(sessions, uid, "では土曜で", {"intent": "new", "date": SATURDAY.isoformat()})
    assert state["mode"] == "autopilot_booking_confirm" and "15:00〜" in text, text
