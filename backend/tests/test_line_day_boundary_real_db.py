"""LINE自動予約：下書き・確認待ちは「その日のうちだけ」。日をまたいだら捨てて、会話の始まりとして扱う（Q43・オーナー 2026-12-19）。

前の日の確認のボタン［はい］が押されても予約は作らない。ボタンの種類（確認・候補・変更・取消の選び）に関わらず同じ。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.api.line import _conversation_is_expired
from app.models.line_user_state import LineUserState
from app.utils.datetime_jst import JST, now_jst
from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import _buttons, _day, _patient, _state, clinic, send, tap
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_menu_real_db import _reservations


def _at(day: str, hhmm: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{hhmm}:00").replace(tzinfo=JST)


@pytest.mark.parametrize(
    "last, now, mode, expected",
    [
        # 日をまたいだ：1時間たっていなくても捨てる
        ("2026-12-18 23:50", "2026-12-19 00:10", "autopilot_booking_confirm", True),
        ("2026-12-18 09:00", "2026-12-19 09:00", "waiting_datetime", True),
        # 同じ日のうちは、何時間あいても残す（Q43：残すのはその日のうち。以前の1時間の決まりは 2026-12-23 にやめた）
        ("2026-12-19 10:00", "2026-12-19 10:30", "autopilot_booking_confirm", False),
        ("2026-12-19 10:00", "2026-12-19 11:00", "autopilot_booking_confirm", False),
        ("2026-12-19 00:05", "2026-12-19 23:55", "autopilot_setup_name_phone", False),
        # 手続きの途中でないときは、日をまたいでも何も捨てない
        ("2026-12-18 09:00", "2026-12-19 09:00", "idle", False),
        # 本人確認の入力の途中も同じ
        ("2026-12-18 23:55", "2026-12-19 00:05", "autopilot_setup_name_phone", True),
    ],
)
def test_the_conversation_expires_when_the_day_changes(last, now, mode, expected):
    state = {"mode": mode, "last_activity_at": _at(last[:10], last[11:]).isoformat()}
    assert _conversation_is_expired(state, _at(now[:10], now[11:])) is expected


async def _age(sessions, uid: str, *, days: int = 1) -> None:
    """会話の最後の動きを、days 日前（同じ時刻）に戻す。"""
    async with sessions() as db:
        row = (await db.execute(select(LineUserState).where(LineUserState.line_user_id == uid))).scalar_one()
        context = dict(row.context_data or {})
        context["last_activity_at"] = (now_jst() - timedelta(days=days)).isoformat()
        row.context_data = context
        await db.commit()


@pytest.mark.asyncio
async def test_yesterdays_yes_button_does_not_book():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        asked, _ = await say(sessions, uid, f"{day.month}/{day.day}の15時から予約したいです",
                             {"intent": "new", "date": day.isoformat(), "time": "15:00"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm"
        await _age(sessions, uid)

        sent, _ = await press(sessions, uid, asked, "はい")
        state = await _state(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert booked == [], "前の日の確認の［はい］で予約を作った"
    assert state["mode"] == "idle" and state["draft"] == {}
    assert sent, "会話の始まりとして何も返さなかった"


@pytest.mark.asyncio
async def test_yesterdays_time_answer_starts_over_instead_of_continuing_the_draft():
    """前の日の下書きに続ける形の時刻の答え（「13時で」）も、下書きに続けず会話の始まりとして扱う。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        await say(sessions, uid, f"{day.month}/{day.day}に予約したいです", {"intent": "new", "date": day.isoformat()})
        await _age(sessions, uid)
        sent, _ = await say(sessions, uid, "13時で", {"intent": "new", "time": "13:00"})
        state = await _state(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert booked == []
    assert state["draft"].get("date") != day.isoformat(), "前の日の下書きの日付に続けた"
    assert "13:00" not in _text(sent) or "確認" not in _text(sent)


@pytest.mark.asyncio
async def test_yesterdays_cancel_selection_button_is_not_followed():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        first, second = _day(5), _day(6)
        a = await _reserve(sessions, patient_id, ids["tokita"], first, "11:00", 60, menus["muscle"], menus["self_pay_color"])
        await _reserve(sessions, patient_id, ids["tokita"], second, "11:00", 60, menus["muscle"], menus["self_pay_color"])
        asked = await send(sessions, uid, "キャンセルしたいです", {"intent": "cancel"})
        buttons = [b for b in _buttons(asked) if "cancel_select" in str(b.get("data"))]
        assert buttons, [b.get("data") for b in _buttons(asked)]
        await _age(sessions, uid)

        await tap(sessions, uid, buttons[0]["data"])
        state = await _state(sessions, uid)
        reservation = await _get(sessions, a)

    assert state["mode"] != "autopilot_cancel_confirm", "前の日の選び方のボタンで、取消の確認へ進んだ"
    assert reservation.status == "CONFIRMED"
