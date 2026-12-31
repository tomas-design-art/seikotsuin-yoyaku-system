"""LINE自動予約：本人確認が済んだときの LINE の結び付けを、本物の PostgreSQL と実際のメッセージ処理で固定する。

決めごと：
  - その患者にすでに別の LINE が結び付いているときは、上書きしない。医院への電話を案内して終える
    （Q42 と同じ終わり方。手動対応にはしない・A10・I3）
  - 同じ LINE の結び直し・まだ何も結び付いていない患者は、今までどおり結び付けて完了を伝える
"""
from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest

from app.api import line
from app.models.patient import Patient
from tests.test_line_change_cancel_real_db import _set_state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, say
from tests.test_line_non_text_events_real_db import _saved

# 実在しない氏名・電話・生年月日（見本）
NAME, READING, PHONE, BIRTH = "見本 花子", "みほん はなこ", "09000000000", date(1990, 4, 1)
OTHER = {"intent": "other", "has_reservation_intent": False}
# 本人確認の2つの照合：電話番号と、読み仮名＋生年月日
WAYS = {
    "phone": ("autopilot_setup_name_phone", {}, f"{NAME} {PHONE}"),
    "reading": ("autopilot_setup_reading_birth", {"setup_name": NAME, "setup_phone": "09000000001"}, f"{READING} 1990-04-01"),
}
BOTH_WAYS = pytest.mark.parametrize("way", list(WAYS))


async def _registered(sessions, line_id: str | None, *, enabled: bool = False, phone: str = PHONE) -> int:
    async with sessions() as db:
        patient = Patient(
            name=NAME, reading=READING, phone=phone, birth_date=BIRTH, line_id=line_id, line_autopilot_enabled=enabled
        )
        db.add(patient)
        await db.commit()
        return patient.id


async def _link(sessions, patient_id: int) -> tuple[str | None, bool]:
    async with sessions() as db:
        patient = await db.get(Patient, patient_id)
        return patient.line_id, bool(patient.line_autopilot_enabled)


async def _identify(sessions, uid: str, way: str) -> list[dict]:
    mode, draft, words = WAYS[way]
    await _set_state(sessions, uid, mode, dict(draft))
    sent, _ = await say(sessions, uid, words, OTHER)
    return sent


@BOTH_WAYS
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.asyncio
async def test_a_patient_linked_to_another_line_is_not_relinked(way, enabled):
    async with clinic() as (sessions, _ids):
        first, second = f"U-{uuid4().hex}", f"U-{uuid4().hex}"
        patient_id = await _registered(sessions, first, enabled=enabled)
        sent = await _identify(sessions, second, way)
        link = await _link(sessions, patient_id)
        after = await _saved(sessions, second)

    assert link == (first, enabled)
    assert "医院に直接お電話ください" in _text(sent), _text(sent)
    assert "連携が完了" not in _text(sent) and "担当者" not in _text(sent) and NAME not in _text(sent)
    assert after["mode"] == "idle" and not after["draft"], after


@BOTH_WAYS
@pytest.mark.asyncio
async def test_the_first_line_keeps_working_after_someone_else_tried(way):
    async with clinic() as (sessions, _ids):
        first, second = f"U-{uuid4().hex}", f"U-{uuid4().hex}"
        await _registered(sessions, first, enabled=True)
        await say(sessions, second, line.AUTOPILOT_SETUP_KEYWORD, OTHER)
        await _identify(sessions, second, way)
        kept, _ = await say(sessions, first, "営業時間を教えてください", {"intent": "question"})
        silent, _ = await say(sessions, second, "営業時間を教えてください", {"intent": "question"})

    assert kept
    assert silent == [], "医院への電話を案内したばかりの人に、また名前と電話番号を聞いた（A13・A15）"


@BOTH_WAYS
@pytest.mark.asyncio
async def test_a_patient_without_a_line_is_linked_as_before(way):
    async with clinic() as (sessions, _ids):
        uid = f"U-{uuid4().hex}"
        patient_id = await _registered(sessions, None)
        sent = await _identify(sessions, uid, way)
        link = await _link(sessions, patient_id)
        after = await _saved(sessions, uid)

    assert link == (uid, True)
    assert "連携が完了" in _text(sent) and after["mode"] == "idle"


@BOTH_WAYS
@pytest.mark.asyncio
async def test_the_same_line_can_be_linked_again(way):
    async with clinic() as (sessions, _ids):
        uid = f"U-{uuid4().hex}"
        patient_id = await _registered(sessions, uid)
        sent = await _identify(sessions, uid, way)
        link = await _link(sessions, patient_id)

    assert link == (uid, True)
    assert "連携が完了" in _text(sent)


@BOTH_WAYS
@pytest.mark.asyncio
async def test_a_line_already_linked_to_another_patient_ends_with_the_phone_guidance(way):
    """この LINE が別の患者に結び付いているとき（今までは手動対応で止まっていた）。どちらの結び付きも動かさない。"""
    async with clinic() as (sessions, _ids):
        uid = f"U-{uuid4().hex}"
        async with sessions() as db:
            db.add(Patient(name="見本 太郎", line_id=uid, line_autopilot_enabled=False))
            await db.commit()
        patient_id = await _registered(sessions, None)
        sent = await _identify(sessions, uid, way)
        link = await _link(sessions, patient_id)
        after = await _saved(sessions, uid)

    assert link == (None, False)
    assert "医院に直接お電話ください" in _text(sent) and "担当者" not in _text(sent), _text(sent)
    assert after["mode"] == "idle"
