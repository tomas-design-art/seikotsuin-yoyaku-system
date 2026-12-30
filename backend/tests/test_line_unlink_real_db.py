"""LINE自動予約：スタッフが患者さんの画面で「LINEの連携を外す」（A13・CD67）。本物の PostgreSQL で固定する。

オーナーの判断 2026-12-23（docs/line-autopilot/01_正解の一覧.md の A13、03 の CD67）：
  - 登録済みの患者さんが別の LINE から同じ名前・電話番号で登録しようとしたら、自動でつながず電話を案内する
  - スタッフが画面で前の LINE を外すと、新しい LINE で登録できる
  - 外したら、その LINE の途中の会話も捨てる。外した LINE に、前の患者さんの予約を見せない・動かさない
  - A12 の止めは患者さんに付くので、外しても残る
"""
from __future__ import annotations

import json
from uuid import uuid4

import pytest

from app.models.audit_log import AuditLog
from app.models.line_user_state import LineUserState
from app.models.notification_log import NotificationLog
from app.models.patient import Patient
from app.models.reservation import Reservation
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import YES, _at, _book, _buttons, _day, _set_state, clinic
from tests.test_line_robust_real_db import _stamp
from tests.test_line_staff_stop_real_db import (
    BOTH_WAYS,
    NAME,
    OPERATOR,
    PHONE,
    RESUME,
    STOP,
    _registered,
    _rows,
    deliver,
    event,
    identify,
    press,
)

UNLINK = "line-unlink"


async def _links(sessions) -> list[tuple]:
    return [(p.id, p.line_id, p.line_autopilot_enabled) for p in await _rows(sessions, Patient)]


# ─── 外す前：自動でつながない（今ある動きを固定する） ───


@BOTH_WAYS
@pytest.mark.asyncio
async def test_another_line_is_not_linked_by_itself_and_no_patient_is_added(way):
    async with clinic() as (sessions, _ids):
        first, second = f"U-{uuid4().hex}", f"U-{uuid4().hex}"
        patient_id = await _registered(sessions, first)
        world = await identify(sessions, second, way)
        links = await _links(sessions)

    assert "医院に直接お電話ください" in world.text, world.text
    assert links == [(patient_id, first, True)]


# ─── 外したあと：新しい LINE で登録できる ───


@BOTH_WAYS
@pytest.mark.asyncio
async def test_after_unlinking_the_new_line_can_be_registered_as_the_same_patient(way):
    """外す → 新しい LINE で同じ名前・電話番号（または読み仮名と生年月日）→ 同じ患者さんにつながり、前の予約をそのまま扱える。"""
    async with clinic() as (sessions, ids):
        first, second = f"U-{uuid4().hex}", f"U-{uuid4().hex}"
        day = _day(9)
        patient_id = await _registered(sessions, first)
        await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        shown = await press(sessions, patient_id, UNLINK)
        between = await _links(sessions)
        await identify(sessions, second, way)
        links = await _links(sessions)
        asked = await deliver(
            sessions, event(second, "text", "予約をキャンセルしたいです"), rollout="autopilot", parse={"intent": "cancel"}
        )

    assert shown["line_linked"] is False
    assert between == [(patient_id, None, False)]
    assert links == [(patient_id, second, True)]
    assert _stamp(day, "13:00") in asked.text, asked.text


# ─── 外した LINE からは、前の患者さんの予約が見えない・動かせない ───


@pytest.mark.parametrize("rollout", ["legacy", "autopilot", "all"])
@pytest.mark.parametrize("way", ["words", "old_yes", "old_choice"])
@pytest.mark.asyncio
async def test_the_unlinked_line_cannot_touch_the_reservation(way, rollout):
    """取消の確認の途中で外す。前の［はい］・前の予約のボタンには何もしない（A8）。

    「キャンセルしたいです」の文は、登録の無い人と同じく本人確認から始まる（A14）。前の予約のことは言わない。
    """
    async with clinic() as (sessions, ids):
        uid = f"U-{uuid4().hex}"
        patient_id = await _registered(sessions, uid)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        asked = await deliver(
            sessions, event(uid, "text", "予約をキャンセルしたいです"), rollout="autopilot", parse={"intent": "cancel"}
        )
        yes = next(button["data"] for button in _buttons(asked.sent) if button.get("label") == "はい")
        await press(sessions, patient_id, UNLINK)
        states = await _rows(sessions, LineUserState)
        late = {
            "words": event(uid, "text", "予約をキャンセルしたいです"),
            "old_yes": event(uid, "button", yes),
            "old_choice": event(uid, "button", f"action=cancel_select&reservation_id={own}"),
        }[way]
        world = await deliver(sessions, late, rollout=rollout, parse={"intent": "cancel"})
        reservation = (await _rows(sessions, Reservation))[0]
        notices = await _rows(sessions, NotificationLog)

    assert states == [], "外した LINE の会話が残っている"
    if way == "words":
        assert "お名前" in world.text and "電話番号" in world.text, world.text
        assert _stamp(_day(9), "13:00") not in world.text and "13:00" not in world.text, world.text
    else:
        assert world.calls == []
    assert reservation.status == "CONFIRMED"
    assert notices == []


@pytest.mark.asyncio
async def test_the_unlinked_line_sees_nothing_of_the_former_patient_after_registering_as_someone_else():
    """外した LINE を別の人が使って新しく登録する：前の患者さんの予約・取り消した予約の話が出ない。前の［はい］でも動かない。"""
    async with clinic() as (sessions, ids):
        uid = f"U-{uuid4().hex}"
        first_day, second_day = sorted((_day(9), _day(12)))
        former = await _registered(sessions, uid)
        await _setup(sessions)
        gone = await _book(sessions, former, ids["tokita"], first_day, "13:00")
        kept = await _book(sessions, former, ids["tokita"], second_day, "15:00")
        asked = await deliver(
            sessions, event(uid, "button", f"action=cancel_select&reservation_id={gone}"), rollout="autopilot"
        )
        yes = next(button["data"] for button in _buttons(asked.sent) if button.get("label") == "はい")
        await deliver(sessions, event(uid, "button", yes), rollout="autopilot")
        await press(sessions, former, UNLINK)
        async with sessions() as db:
            db.add(Patient(name="見本 次郎", phone="09000000002", line_id=uid, line_autopilot_enabled=True))
            await db.commit()
        told = []
        for late in (
            event(uid, "button", yes),
            event(uid, "button", f"action=cancel_select&reservation_id={kept}"),
            event(uid, "text", "予約をキャンセルしたいです"),
        ):
            told.append((await deliver(sessions, late, rollout="autopilot", parse={"intent": "cancel"})).text)
        statuses = {row.id: row.status for row in await _rows(sessions, Reservation)}

    assert statuses == {gone: "CANCELLED", kept: "CONFIRMED"}
    for text in told:
        assert _stamp(first_day, "13:00") not in text and _stamp(second_day, "15:00") not in text, text
        assert NAME not in text


@pytest.mark.asyncio
async def test_unlinking_does_not_touch_the_other_patients_on_other_lines():
    async with clinic() as (sessions, _ids):
        mine, others = f"U-{uuid4().hex}", f"U-{uuid4().hex}"
        patient_id = await _registered(sessions, mine)
        other_id = await _registered(sessions, others)
        await _set_state(sessions, mine, "autopilot_booking_confirm", {"autopilot_offer": {"offer_id": "mine"}})
        await _set_state(sessions, others, "autopilot_booking_confirm", {"autopilot_offer": {"offer_id": "others"}})
        await press(sessions, patient_id, UNLINK)
        links = await _links(sessions)
        states = [(state.line_user_id, state.current_step) for state in await _rows(sessions, LineUserState)]

    assert links == [(patient_id, None, False), (other_id, others, True)]
    assert states == [(others, "autopilot_booking_confirm")]


# ─── 止めは患者さんに付く（CD67・CD65） ───


@BOTH_WAYS
@pytest.mark.asyncio
async def test_the_stop_stays_after_unlinking_until_the_staff_resumes(way):
    """止めた人の連携を外しても、止めは残る＝新しい LINE でもつながらない。スタッフが動かしたら登録できる。"""
    async with clinic() as (sessions, _ids):
        first, second = f"U-{uuid4().hex}", f"U-{uuid4().hex}"
        patient_id = await _registered(sessions, first)
        await press(sessions, patient_id, STOP)
        unlinked = await press(sessions, patient_id, UNLINK)
        refused = await identify(sessions, second, way)
        still = await _links(sessions)
        resumed = await press(sessions, patient_id, RESUME)
        await identify(sessions, second, way)
        links = await _links(sessions)

    assert (unlinked["line_linked"], unlinked["line_autopilot_stopped"]) == (False, True)
    assert "医院に直接お電話ください" in refused.text, refused.text
    assert still == [(patient_id, None, False)]
    assert resumed["line_autopilot_stopped"] is False
    assert links == [(patient_id, second, True)]


# ─── 記録 ───


@pytest.mark.asyncio
async def test_unlinking_is_recorded_without_the_line_id():
    async with clinic() as (sessions, _ids):
        uid = f"U-{uuid4().hex}"
        patient_id = await _registered(sessions, uid)
        await press(sessions, patient_id, UNLINK)
        logs = await _rows(sessions, AuditLog)
        patient = (await _rows(sessions, Patient))[0]

    assert [(log.action, log.operator, log.target_id) for log in logs] == [("UNLINK_LINE", OPERATOR, patient_id)]
    assert uid not in json.dumps(logs[0].detail or {})
    assert (patient.name, patient.phone) == (NAME, PHONE), "連携のほかは変えない"
