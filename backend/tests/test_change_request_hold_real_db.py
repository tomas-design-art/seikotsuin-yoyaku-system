"""予約の変更の申請：承認・却下・もう一度の申請が、その申請で押さえた枠（HOLD）だけを相手にする。

変更の申請は、元の予約を「変更の申請中」にして、新しい枠を HOLD で押さえる。どの予約の確保かは備考の
「変更元: 予約#番号」に書いてある（DB の列は増やさない）。

決めごと：
  - 番号がちょうど合い、患者さんも同じ確保だけを確定する（予約#12 の承認が、予約#120〜#129 の確保に当たらない）
  - 確保の期限が切れている・見つからないときは、元の予約を取り消さずに断る（CD76：予約を失う方を避ける。Claude Code が
    2026-12-23 に決めたこと）。元の予約は変更の申請中のままで、却下も、もう一度の申請もできる
  - 却下は変更だけを断る。元の予約は確定に戻る（CD76 と同じ理由。Claude Code が決めたこと）。元の枠に別の予約が
    入っていたら戻さない（CD77：手で動かす予約と同じ断り方）
本物の PostgreSQL と、画面と同じ口を通す。
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.models.notification_log import NotificationLog
from app.models.reservation import Reservation
from app.utils.datetime_jst import now_jst
from tests.test_line_change_cancel_real_db import _at, _book, _day, _reservation, clinic
from tests.test_line_robust_real_db import _all
from tests.test_reservation_line_notice_real_db import _call, _set
from tests.test_same_slot_at_once_real_db import _another_patient, _doubled, _request_change

EXPIRED_TEXT = "新しい枠の確保の期限が切れています。もう一度日時を選んでください"
PAST = timedelta(minutes=-1)


# ─── 道具 ───


async def _press(sessions, reservation_id: int, button: str) -> httpx.Response:
    return await _call(sessions, "POST", f"/api/reservations/{reservation_id}/{button}")


async def _ask(sessions, reservation_id: int, day, start: str, practitioner_id: int | None = None) -> httpx.Response:
    begin = _at(day, start)
    return await _call(sessions, "POST", f"/api/reservations/{reservation_id}/change-request", {
        "new_start_time": begin.isoformat(),
        "new_end_time": (begin + timedelta(minutes=60)).isoformat(),
        "new_practitioner_id": practitioner_id,
    })


async def _asked(sessions, ids, day, start: str = "13:00", to: str = "16:00") -> tuple[int, int, int]:
    """変更の申請が出ている予約。(患者さん, 元の予約, 確保) の番号を返す。"""
    patient_id = await _another_patient(sessions, "見本 次郎")
    own = await _book(sessions, patient_id, ids["tokita"], day, start)
    answer = await _ask(sessions, own, day, to)
    assert answer.status_code == 200, answer.text
    return patient_id, own, answer.json()["hold_reservation"]["id"]


async def _put(sessions, reservation_id: int, patient_id: int, practitioner_id: int, day, start: str, **values) -> None:
    """番号を決めて予約を入れる。"""
    begin = _at(day, start)
    async with sessions() as db:
        db.add(Reservation(**{
            "id": reservation_id, "patient_id": patient_id, "practitioner_id": practitioner_id,
            "start_time": begin, "end_time": begin + timedelta(minutes=60), "status": "CONFIRMED", "channel": "PHONE",
            **values,
        }))
        await db.commit()


def _held_for(reservation_id: int) -> dict:
    return {"status": "HOLD", "notes": f"変更元: 予約#{reservation_id}", "hold_expires_at": now_jst() + timedelta(minutes=10)}


async def _statuses(sessions) -> dict[int, str]:
    return {r.id: r.status for r in await _all(sessions)}


async def _recorded(sessions) -> tuple[list[str], list[str]]:
    """(操作の記録, 知らせ) の種類。"""
    async with sessions() as db:
        actions = (await db.execute(select(AuditLog.action).order_by(AuditLog.id))).scalars().all()
        notices = (await db.execute(select(NotificationLog.event_type).order_by(NotificationLog.id))).scalars().all()
    return list(actions), list(notices)


async def _expire(sessions, hold_id: int, how: str) -> None:
    """確保を使えなくする：期限の処理がまだ見ていない・期限の処理が片づけた・確保そのものが消えている。"""
    if how == "past_the_time":
        await _set(sessions, hold_id, hold_expires_at=now_jst() + PAST)
    elif how == "marked_expired":
        await _set(sessions, hold_id, hold_expires_at=now_jst() + PAST, status="EXPIRED")
    else:
        await _set(sessions, hold_id, notes="")


# ─── 承認：その申請の確保だけを確定する ───


@pytest.mark.asyncio
@pytest.mark.parametrize("same_patient", [False, True])
async def test_approving_12_confirms_the_hold_of_12_and_not_of_120(same_patient):
    """予約#12 と予約#120 の両方に変更の申請が出ている。#12 の承認で、#12 の確保だけが確定する。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        a = await _another_patient(sessions, "見本 次郎")
        b = a if same_patient else await _another_patient(sessions)
        await _put(sessions, 12, a, ids["tokita"], day, "10:00", status="CHANGE_REQUESTED")
        await _put(sessions, 13, a, ids["tokita"], day, "14:00", **_held_for(12))
        await _put(sessions, 120, b, ids["ueda"], day, "11:00", status="CHANGE_REQUESTED")
        await _put(sessions, 121, b, ids["ueda"], day, "15:00", **_held_for(120))
        approved = await _press(sessions, 12, "change-approve")
        rows = await _statuses(sessions)

    assert approved.status_code == 200, approved.text
    assert approved.json() == {
        "old_reservation_id": 12, "old_status": "CANCELLED", "new_reservation_id": 13, "new_status": "CONFIRMED",
    }
    assert rows == {12: "CANCELLED", 13: "CONFIRMED", 120: "CHANGE_REQUESTED", 121: "HOLD"}


@pytest.mark.asyncio
@pytest.mark.parametrize("whose", ["number_120", "another_patient"])
async def test_a_hold_that_is_not_its_own_is_never_confirmed(whose):
    """自分の確保が無いときに、番号の似た確保・番号は同じでも別の患者さんの確保を確定しない。元の予約も失わない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        await _put(sessions, 12, a, ids["tokita"], day, "10:00", status="CHANGE_REQUESTED")
        await _put(sessions, 121, b, ids["ueda"], day, "15:00", **_held_for(120 if whose == "number_120" else 12))
        refused = await _press(sessions, 12, "change-approve")
        rows = await _statuses(sessions)

    assert (refused.status_code, refused.json()["detail"]) == (409, EXPIRED_TEXT)
    assert rows == {12: "CHANGE_REQUESTED", 121: "HOLD"}


@pytest.mark.asyncio
async def test_the_hold_is_found_when_the_staff_added_a_note():
    """確保の備考にスタッフが書き足しても、番号のすぐあとが数字でなければ見つかる。"""
    async with clinic() as (sessions, ids):
        _patient_id, own, hold = await _asked(sessions, ids, _day(9))
        await _set(sessions, hold, notes=f"変更元: 予約#{own}、電話で確認済み")
        approved = await _press(sessions, own, "change-approve")

    assert approved.status_code == 200 and approved.json()["new_reservation_id"] == hold, approved.text


# ─── 承認：確保の期限が切れている（CD76） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["past_the_time", "marked_expired", "missing"])
async def test_approving_without_a_living_hold_is_refused_and_keeps_the_booking(how):
    async with clinic() as (sessions, ids):
        _patient_id, own, hold = await _asked(sessions, ids, _day(9))
        await _expire(sessions, hold, how)
        before = await _statuses(sessions)
        refused = await _press(sessions, own, "change-approve")
        after = await _statuses(sessions)
        actions, notices = await _recorded(sessions)

    assert (refused.status_code, refused.json()["detail"]) == (409, EXPIRED_TEXT)
    assert after == before and after[own] == "CHANGE_REQUESTED"
    assert "CHANGE_APPROVE" not in actions and "change_approved" not in notices


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["past_the_time", "marked_expired", "missing"])
@pytest.mark.parametrize("to", ["16:00", "17:00"])
async def test_the_change_can_be_asked_again_after_the_hold_expired(how, to):
    """もう一度の申請。切れた自分の確保（まだ片づいていないもの）は、同じ枠の申請の邪魔をしない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _patient_id, own, hold = await _asked(sessions, ids, day)
        await _expire(sessions, hold, how)
        if how == "missing":
            await _set(sessions, hold, status="CANCELLED")  # 備考が消えた確保は、枠としては生きている。先に片づけておく
        assert (await _press(sessions, own, "change-approve")).status_code == 409
        again = await _ask(sessions, own, day, to)
        assert again.status_code == 200, again.text
        new = again.json()["hold_reservation"]["id"]
        asked = await _statuses(sessions)
        approved = await _press(sessions, own, "change-approve")
        rows = await _statuses(sessions)
        moved = await _reservation(sessions, new)

    assert (asked[own], asked[new]) == ("CHANGE_REQUESTED", "HOLD")
    assert asked[hold] == ("CANCELLED" if how == "missing" else "EXPIRED")
    assert approved.status_code == 200 and approved.json()["new_reservation_id"] == new, approved.text
    assert (rows[own], rows[new]) == ("CANCELLED", "CONFIRMED")
    assert moved.start_time == _at(day, to)


@pytest.mark.asyncio
async def test_a_second_request_while_the_hold_lives_is_refused_as_before():
    """確保が生きている間の2回目の申請は、今までどおり断る（確保が2つにならない）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _patient_id, own, hold = await _asked(sessions, ids, day)
        refused = await _ask(sessions, own, day, "17:00")
        rows = await _statuses(sessions)

    assert refused.status_code == 400, refused.text
    assert rows == {own: "CHANGE_REQUESTED", hold: "HOLD"}


@pytest.mark.asyncio
async def test_two_requests_at_once_after_the_hold_expired_make_one_hold():
    async with clinic() as (sessions, ids):
        day = _day(9)
        _patient_id, own, hold = await _asked(sessions, ids, day)
        await _expire(sessions, hold, "past_the_time")
        answers = await asyncio.wait_for(asyncio.gather(
            _request_change(sessions, own, None, day, "17:00"),
            _request_change(sessions, own, ids["ueda"], day, "18:00"),
        ), 15)
        holds = [r for r in await _all(sessions) if r.status == "HOLD"]

    assert sorted(isinstance(answer, dict) for answer in answers) == [False, True], answers
    assert 400 in answers
    assert len(holds) == 1


# ─── 却下：変更だけを断る ───


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["living", "past_the_time", "marked_expired", "missing"])
async def test_rejecting_a_change_brings_the_booking_back(how):
    """元の予約は確定に戻り、押さえていた新しい枠は空く。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _patient_id, own, hold = await _asked(sessions, ids, day)
        if how != "living":
            await _expire(sessions, hold, how)
        before = await _statuses(sessions)
        rejected = await _press(sessions, own, "reject")
        rows = await _statuses(sessions)
        kept = await _reservation(sessions, own)
        actions, notices = await _recorded(sessions)
        again = await _press(sessions, own, "change-approve")

    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == rows[own] == "CONFIRMED"
    assert (kept.start_time, kept.practitioner_id) == (_at(day, "13:00"), ids["tokita"])
    if how == "missing":
        assert rows[hold] == before[hold]
    elif how == "marked_expired":
        assert rows[hold] == "EXPIRED"
    else:
        assert rows[hold] == "CANCELLED"
    assert actions[-1] == "REJECT_RESERVATION" and "reservation_rejected" in notices
    assert again.status_code == 400


@pytest.mark.asyncio
async def test_rejecting_does_not_put_the_booking_back_on_a_taken_slot():
    """申請中に元の枠へ別の予約が入っていたら、戻すと二重予約になる。断り、申請中のままにして、日時を選び直せる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _patient_id, own, hold = await _asked(sessions, ids, day)
        await _expire(sessions, hold, "past_the_time")
        other = await _book(sessions, await _another_patient(sessions), ids["tokita"], day, "13:00")
        refused = await _press(sessions, own, "reject")
        rows = await _statuses(sessions)
        doubled = await _doubled(sessions)
        again = await _ask(sessions, own, day, "17:00")

    assert refused.status_code == 409 and "別の予約" in refused.json()["detail"], refused.text
    assert (rows[own], rows[other]) == ("CHANGE_REQUESTED", "CONFIRMED")
    assert doubled == []
    assert again.status_code == 200, again.text


@pytest.mark.asyncio
async def test_rejecting_a_request_for_a_booking_is_as_before():
    """予約の申込み（PENDING）の却下は今までどおり「却下」になる。確定した予約は却下できない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        patient_id = await _another_patient(sessions)
        pending = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        booked = await _book(sessions, patient_id, ids["tokita"], day, "15:00")
        await _set(sessions, pending, status="PENDING")
        answers = [await _press(sessions, pending, "reject"), await _press(sessions, booked, "reject")]
        rows = await _statuses(sessions)

    assert [answer.status_code for answer in answers] == [200, 400]
    assert rows == {pending: "REJECTED", booked: "CONFIRMED"}
