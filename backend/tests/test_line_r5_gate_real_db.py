"""会話をやめる読み取り（Gemini）より先に、今日をやめる・別の日を言う文と、遅刻のあとのずらす文をコードで受ける
（正解 D19・A99・I4・F9／CD51）を、本物の PostgreSQL で固定する。

Claude Code が決めたこと：
- 入口の判定は1つの述語（_today_turned_down_applies）にして、会話をやめる関所と受け口の両方が使う。旗の有無で分けない（CD51）。
- 量が動詞のあとに来る「遅らせたいんですけど…30分」は、同じ意味の語順の違いなので F9 として同じ計算に流す。
- ずらす語はあるが量が無い文（「遅らせたいです」だけ）は了解で終えず、何分ずらすかを聞く。聞く文はコードが作る。
- 「やっぱり20分遅れます」「少し遅れそうです」（遅れ）は、今までどおり了解で終える。

「いま」は 2026-12-22(火) 10:15 に固定する。AI の読み取りは固定の値（Gemini は呼ばない）。
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.api import line
from tests.test_line_change_cancel_real_db import clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import _now, _say_at, _state
from tests.test_line_shorten_real_db import TODAY, TOMORROW, _booked
from tests.test_line_today_options_real_db import (
    _APOLOGY,
    _ask,
    _buttons,
    _declined_today,
    _no_tomorrow,
    _other_day,
    _ready,
    _usual,
)

_ABANDON = {"action": "abandon_booking", "confidence": "high"}
_RESTART = {"action": "restart_booking", "confidence": "high"}
_DECLINES = ["今日は無理です", "今日はちょっと難しいです", "今日はやめておきます"]


def _control(result: dict) -> AsyncMock:
    return AsyncMock(return_value=result)


# ─── 述語（入口の判定は1つ） ───


def _draft_today() -> dict:
    return {"date": line.now_jst().date().isoformat()}


def test_the_predicate_is_shared_by_the_gate_and_the_handler():
    import inspect

    assert hasattr(line, "_today_turned_down_applies")
    assert "_today_turned_down_applies(" in inspect.getsource(line._handle_today_turned_down)
    # 定義・受け口・関所の3か所だけで使う（条件を別に書かない）
    assert inspect.getsource(line).count("_today_turned_down_applies(") == 3


@pytest.mark.parametrize("text", _DECLINES)
def test_predicate_applies_to_declining_today_in_any_booking_mode_with_or_without_the_flag(text):
    for mode in ("adjusting", "autopilot_slot_confirm", "autopilot_booking_confirm"):
        for draft in (_draft_today(), {**_draft_today(), "autopilot_today_declined": True}):
            assert line._today_turned_down_applies(text, draft, mode, None) is True


@pytest.mark.parametrize("text", ["今日は難しいですか？", "キャンセルします、今日は無理です"])
def test_predicate_does_not_apply_to_questions_or_cancellations(text):
    assert line._today_turned_down_applies(text, _draft_today(), "adjusting", None) is False


def test_predicate_does_not_apply_when_the_talk_is_not_about_today_or_in_another_mode():
    other_day = {"date": "2026-12-30"}
    assert line._today_turned_down_applies("今日は無理です", other_day, "adjusting", None) is False
    assert line._today_turned_down_applies("今日は無理です", _draft_today(), "waiting_menu", None) is False


def test_predicate_applies_to_naming_another_day():
    assert line._today_turned_down_applies("やっぱり明日にしてください", _draft_today(), "adjusting", None) is True


# ─── J62：会話をやめる読み取りより先に受ける ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text", _DECLINES)
async def test_j62_declining_today_after_unmet_today_is_taken_before_the_abandon_reading(text):
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        control = _control(_ABANDON)
        with patch("app.api.line.classify_conversation_control", new=control):
            sent, _ = await _say_at(sessions, uid, _now(10, 16), text, {"intent": "cancel", "has_reservation_intent": False})
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    reply = _text(sent)
    assert control.await_count == 0, "今日の断りは、会話をやめる読み取りに回さない"
    assert _APOLOGY in reply and "何日" in reply, reply
    assert "またいつでも" not in reply, reply
    assert state["mode"] == "waiting_datetime", state
    assert _no_tomorrow(reply) and not _buttons(sent)
    assert _booked(rows, TODAY) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", _DECLINES)
async def test_declining_today_without_the_flag_asks_which_day_without_apology_and_without_the_abandon_reading(text):
    """今日が取れていた確認のあとの「今日はやめておきます」：おわびなしで日を聞く。取消と読まない（CD51）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        first = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        before = await _state(sessions, uid)
        control = _control(_ABANDON)
        with patch("app.api.line.classify_conversation_control", new=control):
            sent, _ = await _say_at(sessions, uid, _now(10, 16), text, {"intent": "cancel", "has_reservation_intent": False})
        state = await _state(sessions, uid)

    assert before["mode"] == "autopilot_booking_confirm", _text(first)
    reply = _text(sent)
    assert control.await_count == 0
    assert "何日" in reply and _APOLOGY not in reply and "またいつでも" not in reply, reply
    assert state["mode"] == "waiting_datetime", state


@pytest.mark.asyncio
async def test_d19_another_day_read_as_restart_is_still_taken_by_the_code_after_unmet_today():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        control = _control(_RESTART)
        with patch("app.api.line.classify_conversation_control", new=control):
            sent, _ = await _say_at(sessions, uid, _now(10, 16), "やっぱり明日にしてください", _other_day())
        state = await _state(sessions, uid)

    reply = _text(sent)
    assert control.await_count == 0
    assert _APOLOGY in reply and "何時" in reply, reply
    assert state["mode"] == "waiting_datetime" and state["draft"]["date"] == TOMORROW.isoformat()


@pytest.mark.asyncio
async def test_another_day_read_as_restart_is_not_reset_even_without_the_flag():
    """今日が取れていた確認のあとの「やっぱり明日」：おわびなしのふだんの言い直し（A12）。会話を捨てない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        control = _control(_RESTART)
        with patch("app.api.line.classify_conversation_control", new=control):
            sent, _ = await _say_at(sessions, uid, _now(10, 16), "やっぱり明日にしてください", _other_day())
        state = await _state(sessions, uid)

    assert control.await_count == 0
    assert _APOLOGY not in _text(sent)
    assert state["mode"] not in (None, "idle"), state


@pytest.mark.asyncio
async def test_a_real_abandon_still_goes_through_the_abandon_reading():
    """今日の話でない別れのあいさつは、今までどおり会話をやめる読み取りで受ける。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        control = _control(_ABANDON)
        with patch("app.api.line.classify_conversation_control", new=control):
            await _say_at(sessions, uid, _now(10, 16), "もういいです", {"intent": "other", "has_reservation_intent": False})
        state = await _state(sessions, uid)

    assert control.await_count == 1
    assert state["mode"] in (None, "idle")


# ─── J33：遅刻の連絡のあとの「やっぱり30分遅らせたい」（I4・F9） ───

from tests.test_line_change_buttons_real_db import _get  # noqa: E402
from tests.test_line_change_cancel_real_db import _at, _day, send, tap  # noqa: E402
from tests.test_line_change_cancel_real_db import _state as _live_state  # noqa: E402
from tests.test_line_e2e_findings_real_db import (  # noqa: E402
    _LATE_READ_AS_CHANGE,
    _usual_patient,
)
from tests.test_line_change_buttons_real_db import _reserve  # noqa: E402

_CHANGE_READ = {"intent": "change", "has_reservation_intent": True, "constraints": ["later"]}
_ACK = {"intent": "other", "polarity": "affirmative", "has_reservation_intent": False, "reply_action": "no_reply"}


@pytest.mark.parametrize(
    "text, minutes",
    [
        ("30分遅らせたい", 30),
        ("やっぱり30分遅らせたいです", 30),
        ("やっぱり遅らせたいんですけど…30分", 30),
        ("遅らせたいんですけど、1時間くらいお願いできますか", 60),
        ("遅らせたいのですが1時間半ほど", 90),
        ("30分早めたい", -30),
        ("早めたいんですけど…30分", -30),
        ("繰り上げたいんですが30分", -30),
    ],
)
def test_the_shift_amount_is_read_in_either_word_order(text, minutes):
    assert line._shift_request_minutes(text) == minutes


@pytest.mark.parametrize(
    "text",
    ["やっぱり20分遅れます", "少し遅れそうです", "早めに行きます", "遅らせたいです。11時30分にお願いします", "遅れそうです、30分くらい"],
)
def test_lateness_and_amountless_or_clock_sentences_are_not_a_shift_amount(text):
    assert line._shift_request_minutes(text) is None


def test_a_shift_word_without_an_amount_is_found_with_its_direction():
    assert line._shift_word_without_amount("遅らせたいです") == "later"
    assert line._shift_word_without_amount("やっぱり早めたいです") == "earlier"
    assert line._shift_word_without_amount("遅らせたいんですけど…30分") is None
    assert line._shift_word_without_amount("やっぱり20分遅れます") is None
    assert line._shift_word_without_amount("早めに行きます") is None


async def _late_then(sessions, ids, said: str, parse: dict | None = None):
    day = _day()
    uid, patient_id, menus = await _usual_patient(sessions, ids)
    own = await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])
    first = await send(sessions, uid, "10分ほど遅れそうです", _LATE_READ_AS_CHANGE)
    assert "施術時間が短くなる" in _text(first)
    sent = await send(sessions, uid, said, parse or _CHANGE_READ)
    return uid, own, day, sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, start, end",
    [
        ("やっぱり30分遅らせたいです", "11:30", "12:30"),
        ("やっぱり遅らせたいんですけど…30分", "11:30", "12:30"),
        ("やっぱり30分早めたいです", "10:30", "11:30"),
        ("やっぱり早めたいんですけど…30分", "10:30", "11:30"),
    ],
)
async def test_j33_shifting_after_a_late_notice_is_not_closed_as_an_acknowledgement(text, start, end):
    async with clinic() as (sessions, ids):
        uid, own, day, sent = await _late_then(sessions, ids, text)
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    reply = _text(sent)
    assert state["mode"] == "autopilot_change_confirm", reply
    assert start in reply and end in reply, reply
    assert "お気をつけて" not in reply, reply
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00")), "確認の前に予約を動かさない"


@pytest.mark.asyncio
async def test_j33_the_shift_is_completed_by_yes_with_the_length_unchanged():
    async with clinic() as (sessions, ids):
        uid, own, day, sent = await _late_then(sessions, ids, "やっぱり遅らせたいんですけど…30分")
        await press(sessions, uid, sent, "はい")
        moved = await _get(sessions, own)

    assert (moved.start_time, moved.end_time) == (_at(day, "11:30"), _at(day, "12:30"))


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["やっぱり遅らせたいです", "やっぱり遅らせたいんですけど"])
async def test_j33_a_shift_word_without_an_amount_asks_how_many_minutes_and_then_uses_the_answer(text):
    async with clinic() as (sessions, ids):
        uid, own, day, sent = await _late_then(sessions, ids, text)
        asked = await _live_state(sessions, uid)
        answered = await send(sessions, uid, "30分です", {"intent": "other", "has_reservation_intent": False})
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    assert "何分" in _text(sent) and "お気をつけて" not in _text(sent), _text(sent)
    assert asked["mode"] == "autopilot_change_datetime"
    reply = _text(answered)
    assert state["mode"] == "autopilot_change_confirm", reply
    assert "11:30" in reply and "12:30" in reply, reply
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


@pytest.mark.asyncio
async def test_j33_an_earlier_shift_word_without_an_amount_asks_and_shifts_earlier():
    async with clinic() as (sessions, ids):
        uid, _own, _day_, sent = await _late_then(sessions, ids, "やっぱり早めたいです")
        answered = await send(sessions, uid, "1時間で", {"intent": "other", "has_reservation_intent": False})

    assert "何分" in _text(sent)
    assert "10:00" in _text(answered) and "11:00" in _text(answered), _text(answered)


@pytest.mark.asyncio
async def test_an_acknowledgement_after_a_late_notice_is_still_closed():
    async with clinic() as (sessions, ids):
        uid, own, day, sent = await _late_then(
            sessions, ids, "了解です、急ぎます", {"intent": "other", "has_reservation_intent": False, "reply_action": "no_reply"}
        )
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    assert "お気をつけて" in _text(sent), _text(sent)
    assert state["mode"] in {None, "idle"}
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["やっぱり20分遅れます", "少し遅れそうです"])
async def test_lateness_after_a_late_notice_is_not_read_as_a_shift(text):
    """「遅れ」（遅刻の連絡）と「遅らせ」（開始をずらす）を混ぜない。遅れは今までどおり遅刻の連絡の返事で、予約は動かない。"""
    async with clinic() as (sessions, ids):
        uid, own, day, sent = await _late_then(
            sessions, ids, text, {"intent": "other", "has_reservation_intent": False, "reply_action": "no_reply"}
        )
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    assert "何分" not in _text(sent) and "よろしいですか" not in _text(sent), _text(sent)
    assert state["mode"] != "autopilot_change_confirm"
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, start, end",
    [
        ("遅らせたいんですけど…30分", "11:30", "12:30"),
        ("早めたいんですけど…30分", "10:30", "11:30"),
        ("30分遅らせたいです", "11:30", "12:30"),
    ],
)
async def test_the_shift_in_a_new_conversation_reads_the_amount_after_the_word_too(text, start, end):
    """遅刻の連絡を経ない、予約が1件ある人の最初の1通（もう1つの経路）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])
        sent = await send(sessions, uid, text, {"intent": "change"})
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    reply = _text(sent)
    assert state["mode"] == "autopilot_change_confirm", reply
    assert start in reply and end in reply, reply
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


@pytest.mark.asyncio
async def test_a_shift_word_without_an_amount_in_a_new_conversation_asks_how_many_minutes():
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])
        sent = await send(sessions, uid, "遅らせたいです", {"intent": "change"})
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    assert "何分" in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_change_datetime"
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))
