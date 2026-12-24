"""LINE自動予約：途中の会話は「その日のうちだけ」残す（正解 Q43・CD17）を、本物の PostgreSQL で固定する。

オーナーの判断（2026-12-19）：下書きも、はい／いいえの確認待ちも、その日のうちだけ残す。日をまたいだら捨てる。
以前は同じ日でも1時間で捨てていて（2026-08-15 の作り）、昼休みのあとの「はい」を受けられなかった。

時間がたってからの「はい」は、その時点で取れるかを見直す：
  - 案内した開始がもう過ぎている → 取らずに、今日の新しい案内（CD29・CD31）。「埋まりました」とは言わない
  - ほかの予約が入った → 取らずに、近い候補（D9・D14）
  - 15分前の決まり（A11）は、案内を出した時刻から数える（CD31。「はい」の時刻では数え直さない）
うまくいかなかった回数の窓と、遅刻の案内の「すぐあと」は、会話を残す長さとは別の役目なので1時間のまま。

「いま」は 2026-12-22(火) に固定する。AI の読み取りは「正しく読めた」ときの値に固定する（Gemini は呼ばない）。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.api import line
from app.models.patient import Patient
from app.models.reservation import Reservation
from app.services.line_state import FAILURE_KEY
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _get, _reserve
from tests.test_line_change_cancel_real_db import _buttons, _patient, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_time_date_real_db import _received_at
from tests.test_line_same_day_lead_real_db import (
    TODAY,
    YES,
    _new,
    _now,
    _press_at,
    _say_at,
    _set_state_at,
    _start,
    _state,
    _tap_at,
)

TOMORROW = TODAY + timedelta(days=1)
_SAYS_FULL = ("満席", "いっぱい", "埋まって", "埋まり")


def _on(rows, day) -> list[str]:
    return sorted(
        f"{r.start_time.astimezone(JST):%H:%M}-{r.end_time.astimezone(JST):%H:%M}"
        for r in rows
        if r.start_time.astimezone(JST).date() == day and r.status == "CONFIRMED"
    )


def _tomorrow(hhmm: str, **extra) -> dict:
    return _new(hhmm, date=TOMORROW.isoformat(), **extra)


# ─── 残す長さ ───


@pytest.mark.parametrize("mode", sorted(line._AUTOPILOT_SETUP_MODES | line._AUTOPILOT_BOOKING_MODES))
def test_every_midway_mode_is_kept_all_day_and_dropped_on_the_next_day(mode):
    morning = datetime(2026, 12, 22, 0, 5, tzinfo=JST)
    state = {"mode": mode, "last_activity_at": morning.isoformat()}
    assert not line._conversation_is_expired(state, datetime(2026, 12, 22, 23, 59, tzinfo=JST))
    assert line._conversation_is_expired(state, datetime(2026, 12, 23, 0, 0, tzinfo=JST))


# ─── 新しい予約の確認 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["button", "text"])
async def test_a_yes_after_the_lunch_break_books_the_confirmed_slot(how):
    """10:15 に「明日の15時」の確認 → 14:00 に「はい」。その日のうちなので受けて、案内した枠を取る。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        asked, _ = await _say_at(sessions, uid, _now(10, 15), "明日の15時でお願いします", _tomorrow("15:00"))
        if how == "button":
            sent, _ = await _press_at(sessions, uid, _now(14, 0), asked, "はい")
        else:
            sent, _ = await _say_at(sessions, uid, _now(14, 0), "はい", YES)
        rows = await _reservations(sessions, patient_id)

    assert _on(rows, TOMORROW) == ["15:00-16:00"], _text(sent)


@pytest.mark.asyncio
async def test_a_late_yes_does_not_take_a_slot_that_someone_else_got_meanwhile():
    """待っている間に院のスタッフが同じ枠へ別の予約を入れた：重ねずに、近い候補を案内する。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        asked, _ = await _say_at(sessions, uid, _now(10, 15), "明日の15時でお願いします", _tomorrow("15:00"))
        await _reserve(sessions, None, ids["tokita"], TOMORROW, "15:00", 60)
        sent, _ = await _press_at(sessions, uid, _now(14, 0), asked, "はい")
        rows = await _reservations(sessions, patient_id)

    assert _on(rows, TOMORROW) == [], _text(sent)
    assert sent and _buttons(sent), "近い候補が出ていない"


@pytest.mark.asyncio
async def test_a_late_yes_to_a_start_that_already_passed_gets_a_new_offer_and_no_booking():
    """今日の 11:00 の確認に 14:00 の「はい」：過ぎた時刻では取らない。「埋まりました」と言わずに新しく案内する（CD29）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        asked, _ = await _say_at(sessions, uid, _now(10, 15), "今日の11時でお願いします", _new("11:00"))
        sent, _ = await _press_at(sessions, uid, _now(14, 0), asked, "はい")
        rows = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert _on(rows, TODAY) == [], text
    assert text and not any(word in text for word in _SAYS_FULL), text
    assert "11:00" not in text, "過ぎた時刻を改めて案内した: " + text


@pytest.mark.asyncio
async def test_a_time_answer_after_hours_continues_the_draft_of_the_same_day():
    """「明日で」→ 何時かの候補 → 3時間後の「13時で」。日付をもう一度聞かない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        await _say_at(sessions, uid, _now(10, 15), "明日予約したいです", {**_tomorrow("15:00"), "time": None})
        sent, _ = await _say_at(
            sessions, uid, _now(13, 30), "13時で",
            {"intent": "new", "time": "13:00", "date": None, "duration_minutes": None, "menu_name": None},
        )
        state = await _state(sessions, uid)

    assert state["draft"].get("date") == TOMORROW.isoformat(), state["draft"]
    assert "13:00" in _text(sent) and "12/23" in _text(sent).replace("12月23日", "12/23"), _text(sent)
    assert "何日" not in _text(sent) and "いつ" not in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_a_cancel_request_after_hours_is_taken_as_a_new_errand():
    """時間がたったあとの別の用件は、今までの決めのとおり受ける：確認の途中の「明日の予約をキャンセルしたい」は取消の確認へ。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        kept = await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "10:00", 60, menus["muscle"], menus["self_pay_color"])
        await _say_at(sessions, uid, _now(10, 15), "明日の15時でお願いします", _tomorrow("15:00"))
        await _say_at(sessions, uid, _now(14, 0), "明日の10時の予約をキャンセルしたいです",
                      {"intent": "cancel", "current_date": TOMORROW.isoformat(), "current_time": "10:00"})
        state = await _state(sessions, uid)
        reservation = await _get(sessions, kept)

    assert state["mode"] in {"autopilot_cancel_confirm", "autopilot_cancel_select"}, state["mode"]
    assert reservation.status == "CONFIRMED"


# ─── 変更・取消の確認 ───


async def _asked_to_move(sessions, ids):
    uid, patient_id, menus = await _start(sessions, ids)
    target = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "10:00", 60, menus["muscle"], menus["self_pay_color"])
    asked, _ = await _say_at(
        sessions, uid, _now(10, 15), "明日の10時の予約を15時に変更してください",
        {"intent": "change", "current_date": TOMORROW.isoformat(), "current_time": "10:00",
         "date": TOMORROW.isoformat(), "time": "15:00"},
    )
    assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(asked)
    return uid, patient_id, target, asked


@pytest.mark.asyncio
async def test_a_late_yes_to_a_change_moves_the_reservation():
    async with clinic() as (sessions, ids):
        uid, patient_id, _target, asked = await _asked_to_move(sessions, ids)
        sent, _ = await _press_at(sessions, uid, _now(14, 0), asked, "はい")
        rows = await _reservations(sessions, patient_id)

    assert _on(rows, TOMORROW) == ["15:00-16:00"], _text(sent)


@pytest.mark.asyncio
async def test_a_late_yes_to_a_change_does_not_touch_a_reservation_the_clinic_already_moved():
    """待っている間に院が同じ予約を 12:00 へ動かした：古い確認の［はい］でそのまま動かさず、いまの内容で確かめ直す。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, target, asked = await _asked_to_move(sessions, ids)
        async with sessions() as db:
            row = (await db.execute(select(Reservation).where(Reservation.id == target))).scalar_one()
            row.start_time = row.start_time + timedelta(hours=2)
            row.end_time = row.end_time + timedelta(hours=2)
            await db.commit()
        sent, _ = await _press_at(sessions, uid, _now(14, 0), asked, "はい")
        rows = await _reservations(sessions, patient_id)

    assert _on(rows, TOMORROW) == ["12:00-13:00"], _text(sent)
    assert "12:00" in _text(sent), "院が動かしたあとの内容を伝えていない: " + _text(sent)


@pytest.mark.asyncio
async def test_a_late_yes_to_a_cancel_cancels_the_reservation():
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "10:00", 60, menus["muscle"], menus["self_pay_color"])
        asked, _ = await _say_at(sessions, uid, _now(10, 15), "明日の予約をキャンセルしたいです",
                                 {"intent": "cancel", "current_date": TOMORROW.isoformat()})
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_confirm"
        await _press_at(sessions, uid, _now(14, 0), asked, "はい")
        rows = await _reservations(sessions, patient_id)

    assert _on(rows, TOMORROW) == []


# ─── 本人確認の入力 ───


@pytest.mark.asyncio
async def test_the_identity_entry_is_kept_for_the_day():
    """氏名だけ入れて、2時間後に電話番号：氏名をもう一度聞かない。"""
    async with clinic() as (sessions, ids):
        uid = "U-same-day-setup"
        async with sessions() as db:
            db.add(Patient(name="見本 花子", phone="09000000123", reading="みほん はなこ"))
            await db.commit()
        await _set_state_at(sessions, uid, _now(10, 15), "autopilot_setup_name_phone", {"setup_name": "見本 花子"})
        sent, _ = await _say_at(sessions, uid, _now(12, 30), "090-0000-0123", {"intent": "other"})

    assert "LINE連携が完了" in _text(sent), _text(sent)


# ─── 同じ定数を使っていた、別の役目（1時間のまま） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("gap, expected", [(59, 2), (61, 1)])
async def test_the_failure_count_still_starts_over_after_an_hour(gap, expected):
    """うまくいかなかった回数（1回目はやり直し・2回目は電話の案内）は、1時間あいたら数え直す（I1・I2）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        async with sessions() as db:
            for moment in (_now(10, 0), _now(10, 0) + timedelta(minutes=gap)):
                with _received_at(moment):
                    count = await line.bump_autopilot_failures(db, uid, window=line._FAILURE_COUNT_WINDOW)
            await db.commit()

    assert count == expected and FAILURE_KEY == "autopilot_failures"


@pytest.mark.parametrize("gap, expected", [(59, True), (60, False)])
def test_the_late_notice_followup_still_means_within_an_hour(gap, expected):
    context = {line._LATE_NOTICE_ANSWERED_KEY: _now(10, 0).isoformat()}
    with _received_at(_now(10, 0) + timedelta(minutes=gap)):
        assert line._late_notice_was_just_answered(context) is expected
