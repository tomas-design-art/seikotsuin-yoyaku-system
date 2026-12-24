"""LINE自動予約：新しい予約を作っている途中の「30分遅らせたい」「半分に」（正解 A17・A19・Q41・オーナー 2026-12-19）。

決めごと：
  - 新しい予約の下書きに元の時刻・分数があるとき、元が要る言い方は新しい予約の言い直し。
    ずらした時刻・半分（倍）にした分数はコードが計算し、確認（または近い候補）へ進む
  - 「30分遅らせたい」の30分は施術時間ではない（以前は施術時間30分と読んでいた）
  - すでにある予約は動かさない。20分未満は20分。保険診療（15分固定）は15分のまま
  - 「変更」の語があって予約がある人・すでにある予約を元の日時で指す文は、今までどおり、すでにある予約の話
見るのは下書き・会話の状態・返信の文・予約表（動かないこと）。
"""
from __future__ import annotations

import pytest

from app.api.line import new_booking_relative_restatement
from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import _book, _buttons, _day, _patient, _set_state, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_e2e_findings_real_db import _usual_patient
from tests.test_line_menu_real_db import _reservations

_CHANGE = {"intent": "change"}  # 本物の Gemini は「30分遅らせたい」を変更と読む


# ─── 計算（単体） ───


@pytest.mark.parametrize(
    "text, draft, expected",
    [
        ("30分遅らせたい", {"time": "15:00", "date": "2026-12-29"}, ("15:30で", {"time": "15:30", "date": "2026-12-29"})),
        ("1時間早めたいです", {"time": "15:00"}, ("14:00で", {"time": "14:00", "date": None})),
        ("30分遅らせたい", {"time": "23:45"}, None),                       # 日をまたぐ
        ("30分遅らせたい", {"date": "2026-12-29"}, None),                  # 元の時刻が無い
        ("半分に", {"duration_minutes": 60}, ("30分で", {"duration_minutes": 30})),
        ("施術時間を半分にしてください", {"duration_minutes": 90}, ("45分で", {"duration_minutes": 45})),
        ("倍にしたい", {"duration_minutes": 40}, ("80分で", {"duration_minutes": 80})),
        ("半分に", {"duration_minutes": 10}, ("10分で", {"duration_minutes": 10})),   # 20分の下限は箱へ入れるときに掛かる
        ("半分に", {}, None),                                              # 元の分数が無い
        ("16時に半分で", {"duration_minutes": 60}, None),                   # 時刻を言っている＝別の言い直し
        ("40分にしてください", {"duration_minutes": 60}, None),            # 比ではない
    ],
)
def test_the_shifted_time_and_the_halved_minutes_are_computed_by_the_code(text, draft, expected):
    assert new_booking_relative_restatement(text, draft) == expected


def test_a_fixed_length_menu_keeps_its_minutes():
    assert new_booking_relative_restatement("半分に", {"duration_minutes": 15}, fixed_minutes=15) == ("15分で", {"duration_minutes": 15})


# ─── 本物の PostgreSQL ───


async def _existing_and_new_booking(sessions, ids, *, with_existing: bool = True):
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    rid = None
    if with_existing:
        rid = await _reserve(sessions, patient_id, ids["tokita"], _day(3), "11:00", 60, menus["muscle"], menus["self_pay_color"])
    new_day = _day(9)
    await say(sessions, uid, f"{new_day.month}/{new_day.day}の15時から予約したいです",
              {"intent": "new", "date": new_day.isoformat(), "time": "15:00"})
    assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm"
    return uid, patient_id, rid, new_day


@pytest.mark.asyncio
@pytest.mark.parametrize("with_existing", [False, True])
async def test_shifting_in_the_booking_confirm_moves_the_new_time_and_not_the_minutes(with_existing):
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, new_day = await _existing_and_new_booking(sessions, ids, with_existing=with_existing)
        before = await _get(sessions, rid) if rid else None
        sent, _ = await say(sessions, uid, "30分遅らせたい", _CHANGE)
        state = await _state(sessions, uid)
        after = await _get(sessions, rid) if rid else None
        booked = await _reservations(sessions, patient_id)

    assert state["mode"] == "autopilot_booking_confirm", state["mode"]
    assert state["draft"]["time"] == "15:30" and state["draft"]["date"] == new_day.isoformat(), state["draft"]
    assert state["draft"]["duration_minutes"] == 60, "遅らせる30分を施術時間と読んだ: %s" % state["draft"]
    assert "15:30" in _text(sent) and "はい" in [b.get("label") for b in _buttons(sent)], _text(sent)
    if rid:
        assert (before.start_time, before.end_time) == (after.start_time, after.end_time), "すでにある予約が動いた"
        assert len(booked) == 1, "確認の前に予約が作られた"
    else:
        assert booked == []


@pytest.mark.asyncio
async def test_earlier_is_also_computed():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _rid, _day9 = await _existing_and_new_booking(sessions, ids, with_existing=False)
        sent, _ = await say(sessions, uid, "30分早めたいです", _CHANGE)
        state = await _state(sessions, uid)

    assert state["draft"]["time"] == "14:30", state["draft"]
    assert "14:30" in _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text, minutes", [("半分に", 30), ("施術時間を半分にしてください", 30), ("倍にしてください", 120)])
async def test_halving_and_doubling_in_the_confirm_use_the_minutes_in_the_draft(text, minutes):
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, _new_day = await _existing_and_new_booking(sessions, ids)
        before = await _get(sessions, rid)
        sent, _ = await say(sessions, uid, text, _CHANGE)
        state = await _state(sessions, uid)
        after = await _get(sessions, rid)

    assert state["draft"]["duration_minutes"] == minutes, state["draft"]
    assert state["draft"]["time"] == "15:00", "開始時刻が動いた"
    assert state["mode"] == "autopilot_booking_confirm", state["mode"]
    assert (before.start_time, before.end_time) == (after.start_time, after.end_time)
    assert "はい" in [b.get("label") for b in _buttons(sent)]


@pytest.mark.asyncio
async def test_halving_below_the_floor_becomes_20_minutes_for_a_variable_menu():
    async with clinic() as (sessions, ids):
        d = _day(9)
        uid, _patient_id, menus = await _usual_patient(sessions, ids)
        await _set_state(sessions, uid, "autopilot_confirm_usual", {
            "date": d.isoformat(), "time": "15:00", "menu_id": menus["muscle"], "menu_name": "マッスルセラピー",
            "duration_minutes": 30, "practitioner_id": ids["tokita"], "usual_confirmed": True,
        })
        sent, _ = await say(sessions, uid, "半分に", _CHANGE)
        state = await _state(sessions, uid)

    assert state["draft"]["duration_minutes"] == 20, state["draft"]
    assert state["mode"] == "autopilot_confirm_usual", state["mode"]
    assert "20分" in _text(sent)


@pytest.mark.asyncio
async def test_a_fixed_length_menu_is_not_halved():
    async with clinic() as (sessions, ids):
        d = _day(9)
        uid, _patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        await _set_state(sessions, uid, "autopilot_booking_confirm", {
            "date": d.isoformat(), "time": "15:00", "menu_id": menus["insurance"], "menu_name": "保険診療",
            "duration_minutes": 15,
        })
        await say(sessions, uid, "半分に", _CHANGE)
        state = await _state(sessions, uid)

    assert state["draft"]["duration_minutes"] == 15, state["draft"]


@pytest.mark.asyncio
async def test_doubling_beyond_the_menu_limit_does_not_book_before_yes():
    """倍にして上限（マッスルセラピーは120分）を超えたら、上限を伝えて言い直しを頼む（正解 Q11・A17）。予約は作らず、分数も変えない。"""
    async with clinic() as (sessions, ids):
        d = _day(9)
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        await _set_state(sessions, uid, "autopilot_booking_confirm", {
            "date": d.isoformat(), "time": "15:00", "menu_id": menus["muscle"], "menu_name": "マッスルセラピー",
            "duration_minutes": 90, "practitioner_id": ids["tokita"],
        })
        sent, _ = await say(sessions, uid, "倍に", _CHANGE)
        booked = await _reservations(sessions, patient_id)
        state = await _state(sessions, uid)

    assert booked == []
    assert "120分まで" in _text(sent), _text(sent)
    assert state["draft"]["duration_minutes"] == 90, state["draft"]


@pytest.mark.asyncio
async def test_a_change_word_with_an_existing_reservation_still_means_the_existing_reservation():
    """「予約を30分遅らせたい」（変更の語・予約がある人）は、今までどおりすでにある予約の話。新しい予約の言い直しにしない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, _new_day = await _existing_and_new_booking(sessions, ids)
        await say(sessions, uid, "予約を30分遅らせて変更したいです", _CHANGE)
        state = await _state(sessions, uid)

    assert state["draft"].get("time") != "15:30", "新しい予約の時刻を動かした: %s" % state["draft"]


@pytest.mark.asyncio
async def test_without_an_origin_in_the_draft_nothing_is_computed():
    """下書きに元の時刻が無いときは、新しい予約の言い直しにしない（すでにある予約の話のまま）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        await _set_state(sessions, uid, "waiting_datetime", {"duration_minutes": 60})
        await say(sessions, uid, "30分遅らせたい", _CHANGE)
        state = await _state(sessions, uid)

    assert state["draft"].get("time") in (None, ""), state["draft"]


# ─── 候補が出ている・選んだ枠の確認 ───


async def _offered(sessions, ids):
    """15時が埋まっていて、近い候補を出している（P17）。"""
    uid, patient_id = await _patient(sessions)
    await _setup(sessions)
    d = _day(9)
    await _book(sessions, None, ids["tokita"], d, "15:00", 60)
    await _book(sessions, None, ids["ueda"], d, "15:00", 60)
    sent, _ = await say(sessions, uid, f"{d.month}/{d.day}の15時から60分で予約したいです",
                        {"intent": "new", "date": d.isoformat(), "time": "15:00", "duration_minutes": 60})
    assert (await _state(sessions, uid))["mode"] == "adjusting"
    return uid, d, sent


@pytest.mark.asyncio
async def test_shifting_while_candidates_are_shown_searches_again_around_the_new_time():
    async with clinic() as (sessions, ids):
        uid, d, _offer = await _offered(sessions, ids)
        sent, _ = await say(sessions, uid, "30分遅らせたい", _CHANGE)
        state = await _state(sessions, uid)

    assert state["draft"]["time"] == "15:30" and state["draft"]["duration_minutes"] == 60, state["draft"]
    assert state["mode"] == "adjusting", state["mode"]
    assert "15:30" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_shifting_in_the_slot_confirm_starts_from_the_picked_slot():
    async with clinic() as (sessions, ids):
        uid, d, offer = await _offered(sessions, ids)
        picked, _ = await press(sessions, uid, offer, _buttons(offer)[0]["label"])
        mid = await _state(sessions, uid)
        assert mid["mode"] == "autopilot_slot_confirm", mid["mode"]
        start = mid["draft"]["autopilot_picked_slot"]["start"]
        sent, _ = await say(sessions, uid, "30分遅らせたい", _CHANGE)
        state = await _state(sessions, uid)
        hour, minute = map(int, start.split(":"))
        expected = f"{(hour * 60 + minute + 30) // 60:02d}:{(hour * 60 + minute + 30) % 60:02d}"

    assert state["draft"]["time"] == expected, (start, state["draft"])
    assert state["draft"].get("autopilot_picked_slot") in ({}, None), "選んだ枠を取り下げていない"
    assert state["mode"] in {"adjusting", "autopilot_booking_confirm", "autopilot_slot_confirm"}, state["mode"]
    assert expected in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_halving_in_the_slot_confirm_keeps_the_start_and_halves_the_shown_minutes():
    async with clinic() as (sessions, ids):
        uid, d, offer = await _offered(sessions, ids)
        await press(sessions, uid, offer, _buttons(offer)[0]["label"])
        mid = await _state(sessions, uid)
        picked = mid["draft"]["autopilot_picked_slot"]
        sent, _ = await say(sessions, uid, "半分に", _CHANGE)
        state = await _state(sessions, uid)

    assert state["draft"]["duration_minutes"] == 30, state["draft"]
    assert picked["start"] in _text(sent) or state["draft"]["time"] == picked["start"], (picked, _text(sent))


# ─── 前回と同じ施術時間の確認・日付の聞き返しには効かない ───


@pytest.mark.asyncio
async def test_the_previous_minutes_confirmation_is_left_alone():
    async with clinic() as (sessions, ids):
        d = _day(9)
        uid, _patient_id = await _patient(sessions)
        await _setup(sessions)
        await _set_state(sessions, uid, "autopilot_confirm_previous", {"date": d.isoformat(), "time": "15:00", "duration_minutes": 60})
        await say(sessions, uid, "30分遅らせたい", _CHANGE)
        state = await _state(sessions, uid)

    assert state["draft"].get("time") == "15:00", state["draft"]
