"""今日のやり取り（正解 D18・D19・X8・A99）を、本物の PostgreSQL で固定する。

オーナーの判断（2026-12-19）：
- D18：「今日」の予約で言われた時刻が取れないときは、今日のうちに取れる形を探して聞き返す。同じ担当で施術時間を短くすれば入る枠・
  別の担当なら言われた施術時間のまま入る枠・同じ担当の今日のもっと後の枠。どれも打ち消さない。患者さんが別の日を言うまでは、
  明日以降の枠を案内しない。
- D19：今日の途中で別の日を言われたら、今日取れなかったことをおわびして、その日の何時からかを聞く。そこからは平常どおり。

Claude Code が決めたこと（CD46〜CD52）：今日に何も無いときはおわびして何日かを聞く／案内は同じ担当（時刻順）→ 別の担当／担当を
指名しているときは別の担当を出さない／持ち越すのは担当・メニュー・最初の施術時間だけ／おわびは1回／「今日は無理です」も同じ／
D18 は今日だけ。

「いま」は 2026-12-22(火) 10:15 に固定する。AI の読み取りは「正しく読めた」ときの値に固定する（Gemini は呼ばない）。
"""
from __future__ import annotations

from datetime import time

import pytest
from sqlalchemy import select

from app.models.practitioner import Practitioner
from app.services import slot_scorer
from tests.test_line_change_cancel_real_db import _buttons, _patient, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_shorten_real_db import (
    TODAY,
    TOMORROW,
    _block,
    _booked,
    _set_usual_practitioner,
    _stop,
)
from tests.test_line_same_day_lead_real_db import (
    _CLOCK,
    _now,
    _press_at,
    _say_at,
    _start,
    _state,
    _tap_at,
)
from tests.test_line_time_date_real_db import _received_at

_SAYS_FULL = ("満席", "いっぱい", "埋まって", "埋まり")
_REASONS = ("枠オサエ", "時間休", "休暇", "不在")
_APOLOGY = "本日はご予約をお取りできず申し訳ございません"
_CHANGE = {"intent": "change", "has_reservation_intent": True}


def _usual(time_text: str | None, **extra) -> dict:
    """担当を言わない（いつもの先生で探す）新しい予約の読み取り。"""
    parse = {
        "intent": "new",
        "date": TODAY.isoformat(),
        "duration_minutes": 60,
        "menu_name": "マッスルセラピー",
        **extra,
    }
    if time_text:
        parse["time"] = time_text
    return parse


def _named(time_text: str | None, **extra) -> dict:
    return _usual(time_text, practitioner="時田", **extra)


def _other_day(day=TOMORROW, **extra) -> dict:
    return {"intent": "change", "has_reservation_intent": True, "date": day.isoformat(), **extra}


def _no_tomorrow(text: str) -> bool:
    return "明日" not in text and "12/23" not in text and "12月23日" not in text


def _candidates(state: dict) -> list[dict]:
    return (state["draft"].get("autopilot_offer") or {}).get("candidates") or []


async def _ask(sessions, uid, moment, said, parse):
    """言う。「いつもの」の確認が先に出たら「はい」と答える（そのあとの返事を返す）。"""
    sent, _ = await _say_at(sessions, uid, moment, said, parse)
    if (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual":
        sent, _ = await _press_at(sessions, uid, moment, sent, "はい")
    return sent


async def _ready(sessions, ids, *, usual: bool = True):
    uid, patient_id, menus = await _start(sessions, ids)
    if usual:
        await _set_usual_practitioner(sessions, patient_id, menus["muscle"], ids["tokita"])
    return uid, patient_id, menus


async def _day_busy(sessions, practitioner_id: int, *free: tuple[str, str], day=TODAY) -> None:
    """その人の今日を、free の時間帯だけ空けて、あとは別の患者の予約で埋める。"""
    cursor = "09:00"
    for start, end in sorted(free):
        if cursor < start:
            await _block(sessions, practitioner_id, day, cursor, start)
        cursor = end
    if cursor < "21:00":
        await _block(sessions, practitioner_id, day, cursor, "21:00")


# ─── D18：今日の15時から60分が取れないとき、今日のうちに取れる形 ───


@pytest.mark.asyncio
async def test_d18_short_slot_of_the_usual_practitioner_and_the_full_length_of_another_are_both_offered():
    """時田は 16:10〜16:40 だけ空き、上田は 15:00〜17:00 が空き：短縮（時田 16:10〜30分）と、別の先生の言われた分数
    （上田 15:00〜60分）の両方を、どちらも打ち消さずに案内する（D18・CD32・CD47）。明日以降は出さない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("16:10", "16:40"))
        await _day_busy(sessions, ids["ueda"], ("15:00", "17:00"))
        sent = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    found = [(c["practitioner_id"], c["start"], c["duration_minutes"]) for c in _candidates(state)]
    assert state["mode"] == "adjusting", text
    assert found == [(ids["tokita"], "16:10", 30), (ids["ueda"], "15:00", 60)], found
    assert "16:10" in text and "30分" in text and "15:00" in text and "60分" in text, text
    assert _no_tomorrow(text), "患者さんが別の日を言うまで、明日以降は案内しない（D18）"
    assert not any(word in text for word in _SAYS_FULL), text
    assert state["draft"]["autopilot_today_declined"] is True


@pytest.mark.asyncio
async def test_d18_another_practitioner_is_not_pushed_out_by_the_usual_practitioners_morning_slots():
    """時田は午前〜14:00 に空きがあるが 15:00 以降は埋まり、上田は今日ずっと空き：時田の午前の枠3つで候補が埋まって、上田の
    15:00〜60分が出ない（旧）ことを起こさない（CD32・CD47）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "15:00", "21:00")
        sent = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        state = await _state(sessions, uid)

    found = [(c["practitioner_id"], c["start"], c["duration_minutes"]) for c in _candidates(state)]
    assert (ids["ueda"], "15:00", 60) in found, found
    assert all(start >= "15:00" for _p, start, _m in found), "言われた時刻より前を先頭に出さない（CD34）"
    assert _no_tomorrow(_text(sent))


@pytest.mark.asyncio
async def test_d18_later_slot_of_the_same_practitioner_and_another_practitioner_are_offered_in_that_order():
    """時田は 18:00 から、上田は 15:00〜16:00 を止めている（時間休）が 16:00 から空き：同じ担当の後ろの枠（時田 18:00）が先、
    別の担当（上田 16:00〜60分）が後（D2・CD47）。止めている 15:00 は案内しない・理由を書かない（D15・CD22）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("18:00", "21:00"))
        await _day_busy(sessions, ids["ueda"], ("15:00", "21:00"))
        await _stop(sessions, ids["ueda"], TODAY, "15:00", "16:00", "時間休")
        sent = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    found = [(c["practitioner_id"], c["start"], c["duration_minutes"]) for c in _candidates(state)]
    assert found == [(ids["tokita"], "18:00", 60), (ids["ueda"], "16:00", 60)], found
    assert not any(word in text for word in _REASONS), text
    assert _no_tomorrow(text)


@pytest.mark.asyncio
async def test_d18_a_named_practitioner_never_gets_another_practitioner_offered():
    """「時田先生で」と指名：上田が 15:00 から空いていても、時田の短縮（16:10〜30分）だけ（A4・D8・CD48）。ボタンは1つでも出す（CD47）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
        await _day_busy(sessions, ids["tokita"], ("16:10", "16:40"))
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "時田先生で今日の15時から60分お願いします", _named("15:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    found = [(c["practitioner_id"], c["start"], c["duration_minutes"]) for c in _candidates(state)]
    assert found == [(ids["tokita"], "16:10", 30)], found
    assert "上田" not in text, text
    assert state["mode"] == "adjusting"
    assert _no_tomorrow(text)


@pytest.mark.asyncio
async def test_d18_the_earliest_start_is_15_minutes_after_the_message_not_the_current_time():
    """10:15 に受け取って 10:30 から 30分だけ空き：案内の開始は 10:30（A11）。10:15 は出さない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
        await _day_busy(sessions, ids["tokita"], ("10:15", "11:00"))
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "時田先生で今日の10時半から60分お願いします", _named("10:30"))
        state = await _state(sessions, uid)

    text = _text(sent)
    found = [(c["start"], c["duration_minutes"]) for c in _candidates(state)]
    assert found == [("10:30", 30)], (found, text)
    assert "10:15" not in text


@pytest.mark.asyncio
async def test_d18_first_visit_never_gets_a_shortened_offer_but_the_others_are_offered():
    """初回の人は60分のまま（A4・C16・CD45）：短縮は出さない。別の担当・後ろの枠は出す。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        from tests.test_line_change_buttons_real_db import _setup

        await _setup(sessions)
        await _day_busy(sessions, ids["tokita"], ("16:10", "16:40"))
        await _day_busy(sessions, ids["ueda"], ("17:00", "19:00"))
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の15時から予約したいです", _usual("15:00", duration_minutes=None))
        state = await _state(sessions, uid)

    text = _text(sent)
    found = [(c["practitioner_id"], c["start"], c["duration_minutes"]) for c in _candidates(state)]
    assert found == [(ids["ueda"], "17:00", 60)], (found, text)
    assert "30分" not in text and _no_tomorrow(text)


@pytest.mark.asyncio
async def test_d18_nothing_to_offer_today_apologizes_and_asks_which_day_without_tomorrows_slots():
    """今日は誰もずっと埋まっている（CD46・CD25）：「ご案内できる枠がございません」とおわびして「何日になさいますか？」。
    明日以降の枠・日付は出さない。「満席」「いっぱい」とは言わない（D9）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        sent = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "ご案内できる枠がございません" in text and "何日" in text, text
    assert _no_tomorrow(text) and not any(word in text for word in _SAYS_FULL), text
    assert state["mode"] == "waiting_datetime"


@pytest.mark.asyncio
async def test_d18_the_floor_of_the_shortened_offer_is_20_minutes():
    """時田は 15:30〜15:45（15分）だけ空き：20分に満たないので短縮は出さない（X6・CD39）。ほかに無ければ CD46。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
        await _day_busy(sessions, ids["tokita"], ("15:30", "15:45"))
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "時田先生で今日の15時から60分お願いします", _named("15:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "15分" not in text and "30分" not in text, text
    assert "何日" in text and state["mode"] == "waiting_datetime" and _no_tomorrow(text), text


# ─── D18 の部品（空きから決める） ───


@pytest.mark.asyncio
async def test_build_today_options_unit_kinds_and_order():
    async with clinic() as (sessions, ids):
        await _day_busy(sessions, ids["tokita"], ("16:10", "16:40"), ("18:00", "21:00"))
        await _day_busy(sessions, ids["ueda"], ("15:00", "17:00"))
        with _received_at(_now(10, 15)):
            async with sessions() as db:
                options = await slot_scorer.build_today_options(
                    db, TODAY, 15 * 60, duration=60, min_minutes=20, preferred_practitioner_id=ids["tokita"]
                )
                named = await slot_scorer.build_today_options(
                    db, TODAY, 15 * 60, duration=60, min_minutes=20,
                    preferred_practitioner_id=ids["tokita"], named=True,
                )
                no_short = await slot_scorer.build_today_options(
                    db, TODAY, 15 * 60, duration=60, min_minutes=60,
                    preferred_practitioner_id=ids["tokita"], allow_shorten=False,
                )
    assert [(o.kind, o.practitioner_id, o.start_min, o.minutes) for o in options] == [
        ("a", ids["tokita"], 16 * 60 + 10, 30),
        ("c", ids["tokita"], 18 * 60, 60),
        ("b", ids["ueda"], 15 * 60, 60),
    ]
    assert all(o.practitioner_id == ids["tokita"] for o in named)
    assert [o.kind for o in no_short] == ["c", "b"]


# ─── D19：今日の途中で別の日を言われたら、おわびして何時からかを聞く（平常に戻る） ───


async def _declined_today(sessions, ids, uid, *, short_first: bool = False):
    """時田は 18:00 から、上田は今日ずっと埋まり：時田 18:00〜60分を案内される（今日が取れなかった）。"""
    await _day_busy(sessions, ids["tokita"], ("18:00", "21:00"))
    await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
    sent = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
    return sent


@pytest.mark.asyncio
async def test_d19_other_day_after_a_declined_today_apologizes_once_and_asks_the_time_of_that_day():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids)
        first = await _declined_today(sessions, ids, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "やっぱり明日にしてください", _other_day())
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    assert "18:00" in _text(first)
    text = _text(sent)
    assert _APOLOGY in text and "明日" in text and "何時" in text, text
    assert "18:00" not in text and not _buttons(sent), "候補を並べない（時刻を聞く）"
    assert state["mode"] == "waiting_datetime"
    draft = state["draft"]
    assert draft["date"] == TOMORROW.isoformat() and "time" not in draft
    assert not draft.get("autopilot_offer") and not draft.get("autopilot_today_declined")
    assert _booked(rows, TODAY) == []


@pytest.mark.asyncio
async def test_d19_then_a_time_confirms_normally_with_the_original_length_and_the_same_practitioner():
    """「やっぱり明日」→「10時で」：12/23 10:00・60分・時田で、ふつうの確認（はい／いいえ）。その日の予約として進む。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        await _say_at(sessions, uid, _now(10, 16), "やっぱり明日にしてください", _other_day())
        sent, _ = await _say_at(
            sessions, uid, _now(10, 17), "10時でお願いします",
            {"intent": "new", "time": "10:00", "has_reservation_intent": True},
        )
        state = await _state(sessions, uid)
        await _press_at(sessions, uid, _now(10, 18), sent, "はい")
        rows = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "10:00" in text and "11:00" in text and "時田" in text, text
    assert _APOLOGY not in text, "おわびは1回だけ"
    assert _booked(rows, TOMORROW) == ["10:00-11:00"]


@pytest.mark.asyncio
async def test_d19_the_shortened_length_and_the_today_conditions_are_not_carried_to_the_other_day():
    """短縮（30分）を言ったあとで「やっぱり明日」：分数は最初に言われた60分へ戻る。担当（時田）は残り、今日の時刻・候補・
    短縮の条件は捨てる（CD49）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("16:10", "16:40"))
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        await _say_at(
            sessions, uid, _now(10, 16), "30分でもだめですか？",
            {"intent": "question", "has_reservation_intent": False, "duration_minutes": 30},
        )
        mid = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 17), "やっぱり明日にしてください", _other_day())
        state = await _state(sessions, uid)

    assert mid["draft"]["duration_minutes"] == 30
    draft = state["draft"]
    assert draft["duration_minutes"] == 60, draft
    assert draft["practitioner_id"] and "time" not in draft
    assert not (draft.get("autopilot_filters") or {}).get("duration_flexible")
    assert _APOLOGY in _text(sent)


@pytest.mark.asyncio
async def test_d19_an_intent_change_reading_is_still_a_new_booking_day_not_a_change_of_an_existing_booking():
    """AI が「予約の変更」と読んでも、予約が無い人でも、今日の途中の「明日に変えてください」は新しい予約の日付（CD62）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "明日に変えてください", _other_day(needs_human=True))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _APOLOGY in text and "何時" in text, text
    assert "電話" not in text and state["mode"] == "waiting_datetime"


@pytest.mark.asyncio
async def test_d19_other_day_and_time_in_one_message_apologizes_once_and_confirms_that_time():
    """「明日の10時にしてください」：おわびを一言添えて、その日のその時刻の確認（CD50）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "やっぱり明日の10時にしてください", _other_day(time="10:00")
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert _APOLOGY in text and "10:00" in text and "18:00" not in text, text


@pytest.mark.asyncio
async def test_d19_a_reason_with_a_clock_time_does_not_pick_the_declined_slot():
    """「18時から予定があるので、やっぱり明日にしてください」：案内した 18:00 を選んだと読まない（CD63）。確認（18:00）に進まない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "18時から予定があるので、やっぱり明日にしてください",
            _other_day(time="18:00"),
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] != "autopilot_slot_confirm", text
    assert _APOLOGY in text, text
    assert state["draft"].get("autopilot_picked_slot") in (None, {}), state["draft"]
    assert "18:00" not in text, text


@pytest.mark.asyncio
async def test_a_reason_with_a_clock_time_is_not_a_pick_even_without_a_day_but_a_plain_time_still_picks():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "18時は予定があるので難しいです", {"intent": "other", "has_reservation_intent": True}
        )
        state = await _state(sessions, uid)
        picked, _ = await _say_at(
            sessions, uid, _now(10, 17), "18時でお願いします", {"intent": "other", "has_reservation_intent": True}
        )
        state2 = await _state(sessions, uid)

    assert state["mode"] != "autopilot_slot_confirm", _text(sent)
    assert state2["mode"] == "autopilot_slot_confirm", _text(picked)


@pytest.mark.asyncio
async def test_d19_is_not_used_when_today_had_been_offered_normally_the_other_day_is_an_ordinary_change_of_day():
    """今日が取れていた（15:00 が空いている）あとの「やっぱり明日」は、おわびなしの A12（CD50）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        first = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        before = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "やっぱり明日にしてください", _other_day())

    assert before["mode"] == "autopilot_booking_confirm"
    assert _APOLOGY not in _text(sent), _text(sent)


# ─── A99：「今日は無理です」 ───


@pytest.mark.asyncio
async def test_a99_today_is_not_possible_apologizes_and_asks_which_day_without_offering_or_cancelling():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "今日は無理です", {"intent": "cancel", "has_reservation_intent": False}
        )
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert _APOLOGY in text and "何日" in text, text
    assert "18:00" not in text and _no_tomorrow(text) and not _buttons(sent), text
    assert state["mode"] == "waiting_datetime"
    assert _booked(rows, TODAY) == []


# ─── X8・CD52：探し直しも、今日のときは明日以降へ広げない ───


@pytest.mark.asyncio
async def test_a_time_window_with_nothing_today_does_not_widen_to_tomorrow():
    """今日の候補（時田 18:00）を見たあと「午前中でお願いします」：今日の午前に枠が無く、明日の午前は空き。明日の枠を出さない（D18・CD52）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "午前中でお願いします",
            {"intent": "new", "constraints": ["window:09:00-12:00"], "has_reservation_intent": True},
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _no_tomorrow(text) and not _buttons(sent), text
    assert "本日" in text and state["mode"] == "adjusting", text


@pytest.mark.asyncio
async def test_a_practitioner_change_during_today_never_brings_in_tomorrow():
    """今日の候補（時田 18:00）を見たあと「上田先生で」：上田は今日ずっと埋まり。明日の枠は出さない（D18・CD52）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "上田先生でお願いします", {"intent": "new", "practitioner": "上田", "has_reservation_intent": True}
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _no_tomorrow(text), text
    assert all(c["date"] == TODAY.isoformat() for c in _candidates(state)), _candidates(state)


@pytest.mark.asyncio
async def test_the_day_question_for_today_with_nothing_left_asks_which_day_and_shows_no_tomorrow():
    """営業が終わったあとの「今日の空き状況を教えてください」：今日のうちに取れる形が無い。おわびして何日かを聞く（CD46・J04）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(20, 50), "今日の空き状況を教えてください",
            {"intent": "question", "date": TODAY.isoformat(), "has_reservation_intent": True},
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _no_tomorrow(text) and not _buttons(sent), text
    assert "何日" in text


@pytest.mark.asyncio
async def test_a_yes_after_the_announced_start_passed_offers_todays_forms_and_never_tomorrow():
    """案内した 10:30 に「はい」が 10:31 に届き、10:30 は近すぎる（CD29）：今日のうちの新しい案内（上田の同じ分数）を出す。明日以降は出さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids, usual=False)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "時田先生で今日の10時半から60分お願いします", _named("10:30"))
        await _block(sessions, ids["tokita"], TODAY, "10:30", "21:00")
        late, _ = await _press_at(sessions, uid, _now(10, 31), sent, "はい")
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    text = _text(late)
    assert _no_tomorrow(text), text
    assert "お時間が近くなりました" in text and not any(word in text for word in _SAYS_FULL), text
    assert _booked(rows, TODAY) == []


@pytest.mark.asyncio
async def test_a_new_time_asked_while_choosing_today_gets_the_same_todays_forms():
    """候補（時田 18:00）を見たあと「16時でお願いします」：16:00 の60分は取れない。今日のうちの形（時田 16:10〜30分・18:00〜60分）を
    案内し、明日以降は出さない（D18）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("16:10", "16:40"), ("18:00", "21:00"))
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "16時でお願いします", {"intent": "new", "time": "16:00", "has_reservation_intent": True}
        )
        state = await _state(sessions, uid)

    found = [(c["start"], c["duration_minutes"]) for c in _candidates(state)]
    assert found == [("16:10", 30), ("18:00", 60)], found
    assert _no_tomorrow(_text(sent))


@pytest.mark.asyncio
async def test_a99_after_a_normal_today_confirmation_asks_which_day_without_an_apology():
    """今日が取れていた確認（15:00 は空いている）のあとの「今日は無理です」：おわびなしで何日かを聞く（CD51）。予約は作らない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids)
        await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        before = await _state(sessions, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "今日は無理です", {"intent": "other", "has_reservation_intent": False}
        )
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert before["mode"] == "autopilot_booking_confirm"
    assert "何日" in text and _APOLOGY not in text, text
    assert state["mode"] == "waiting_datetime" and _booked(rows, TODAY) == []


@pytest.mark.asyncio
async def test_the_usual_practitioner_confirmed_is_not_a_named_one_but_a_spoken_name_is():
    from app.api.line import _practitioner_is_named

    assert _practitioner_is_named({"practitioner_id": 1, "assumed_practitioner": False, "usual_confirmed": True}) is False
    assert _practitioner_is_named({"practitioner_id": 1, "assumed_practitioner": False}) is True
    assert _practitioner_is_named({"practitioner_id": 1, "assumed_practitioner": False, "usual_confirmed": True,
                                   "practitioner_named": True}) is True
    assert _practitioner_is_named({"practitioner_id": 1, "assumed_practitioner": "見本 時田"}) is False


def test_a_reason_sentence_is_not_a_pick_by_time_but_a_plain_time_is():
    from app.services import offered_slots

    offer = offered_slots.new_offer([{"date": "2026-12-22", "start": "18:00", "end": "19:00", "practitioner_id": 1}], 60)
    assert offered_slots.selected_index_by_time("18時から予定があるので難しいです", offer) is None
    assert offered_slots.selected_index_by_time("18時でお願いします", offer) == 1
    assert offered_slots.gives_a_reason("18時は無理です") and not offered_slots.gives_a_reason("18時でお願いします")


def test_a_question_about_today_is_not_a_decline_and_tomorrow_given_as_a_reason_is_not_a_change_of_day():
    """「今日は難しいですか？」は尋ねているだけ・「明日は朝が早いので今日の18時で」は日を変えたいのではない（D19・A99の誤読み防止）。"""
    from datetime import date

    from app.api import line

    for asking in ("今日は難しいですか？", "今日はだめですか", "本日は無理でしょうか"):
        assert not line._declines_today(asking), asking
    for decline in ("今日は無理です", "今日はやめておきます", "本日はちょっと難しいです"):
        assert line._declines_today(decline), decline
    today = date(2026, 12, 22)
    assert line._other_day_named("明日は朝が早いので、今日の18時でお願いします", None, today) is None
    assert line._other_day_named("やっぱり明日にしてください", None, today) == date(2026, 12, 23)
    assert line._other_day_named("今日は無理なので明日でお願いします", None, today) == date(2026, 12, 23)
    assert line._other_day_named("18時から予定があるので、やっぱり明日で", None, today) == date(2026, 12, 23)
