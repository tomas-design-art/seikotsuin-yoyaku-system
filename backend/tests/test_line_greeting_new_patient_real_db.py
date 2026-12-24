"""LINE自動予約：来院の記録が無い人に「いつも当院をご利用いただき…」と言わない。

旅 J13（合言葉で新規登録した直後に「予約お願いします」）で「いつも当院をご利用いただきありがとうございます。」と返した。
来院の記録が無い人に「いつも」は事実と違う。挨拶の中身の決めは無いので、Claude Code が決めたこととして、
事実と違う言葉を出さない最小の直しにした：来院の記録（取り消されていない過去の予約）が無い人には、関係性の挨拶を付けない。
来院の記録がある人は今までどおり（その日の最初の1通だけ・B4）。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app.api import line as line_module
from app.models.patient import Patient
from app.models.reservation import Reservation
from app.services import line_state
from app.utils.datetime_jst import JST, now_jst
from tests.test_line_change_cancel_real_db import _patient, clinic

GREETING = "いつも当院をご利用いただきありがとうございます。"
BODY = "ご希望日とご希望のお時間を教えていただけますでしょうか。"


async def _greet(sessions, uid: str, reply: str) -> tuple[str, dict]:
    async with sessions() as db:
        db_token = line_module._AUTOPILOT_DB_CONTEXT.set(db)
        user_token = line_module._AUTOPILOT_USER_CONTEXT.set(uid)
        try:
            result = await line_module._apply_daily_greeting(reply)
            state = await line_state.get_user_state(db, uid)
            await db.commit()
        finally:
            line_module._AUTOPILOT_USER_CONTEXT.reset(user_token)
            line_module._AUTOPILOT_DB_CONTEXT.reset(db_token)
    return result, state["context_data"]


async def _visit(sessions, patient_id: int, practitioner_id: int, *, days_ago: int, status: str = "CONFIRMED") -> None:
    begin = (now_jst() - timedelta(days=days_ago)).replace(microsecond=0)
    async with sessions() as db:
        db.add(Reservation(
            patient_id=patient_id, practitioner_id=practitioner_id, start_time=begin,
            end_time=begin + timedelta(minutes=60), status=status, channel="LINE",
        ))
        await db.commit()


@pytest.mark.asyncio
async def test_a_patient_without_any_visit_gets_no_relationship_greeting():
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        reply, context = await _greet(sessions, uid, f"{GREETING}\n{BODY}")

    assert reply == BODY, reply
    assert line_state.GREETED_ON_KEY not in context, "挨拶していないのに「今日は挨拶済み」にした"


@pytest.mark.asyncio
@pytest.mark.parametrize("greeting", ["いつもお世話になっております。", "いつもお疲れ様です。", "お世話になっております。"])
async def test_other_relationship_greetings_are_dropped_too(greeting):
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        reply, _context = await _greet(sessions, uid, f"{greeting}\n{BODY}")

    assert reply == BODY, reply


@pytest.mark.asyncio
async def test_a_cancelled_or_future_reservation_is_not_a_visit():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _visit(sessions, patient_id, ids["tokita"], days_ago=10, status="CANCELLED")
        await _visit(sessions, patient_id, ids["tokita"], days_ago=-3)
        reply, _context = await _greet(sessions, uid, f"{GREETING}\n{BODY}")

    assert reply == BODY, reply


@pytest.mark.asyncio
async def test_a_patient_with_a_past_visit_still_gets_the_greeting_once_a_day():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _visit(sessions, patient_id, ids["tokita"], days_ago=10)
        first, context = await _greet(sessions, uid, f"{GREETING}\n{BODY}")
        second, _context = await _greet(sessions, uid, f"{GREETING}\n{BODY}")

    assert first.startswith(GREETING), first
    assert context.get(line_state.GREETED_ON_KEY) == now_jst().date().isoformat()
    assert second == BODY, "2通目にも挨拶が付いた（B4）"


@pytest.mark.asyncio
async def test_a_reply_without_a_greeting_is_left_alone_for_a_new_patient():
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        reply, _context = await _greet(sessions, uid, BODY)

    assert reply == BODY


@pytest.mark.asyncio
async def test_the_real_reply_path_drops_the_greeting_a_polished_reply_added():
    """旅 J13：整える AI が頭に挨拶を足しても、来院の記録が無い人には送らない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        async with sessions() as db:
            db_token = line_module._AUTOPILOT_DB_CONTEXT.set(db)
            user_token = line_module._AUTOPILOT_USER_CONTEXT.set(uid)
            try:
                with patch.object(line_module, "plan_for", return_value=None), patch.object(
                    line_module, "compose_reply", new=AsyncMock(return_value=f"{GREETING}\n{BODY}")
                ):
                    reply = await line_module._compose_autopilot_reply("ask_datetime", {"patient_message": "予約お願いします"})
                await db.commit()
            finally:
                line_module._AUTOPILOT_USER_CONTEXT.reset(user_token)
                line_module._AUTOPILOT_DB_CONTEXT.reset(db_token)

    assert "いつも" not in reply and reply == BODY, reply
