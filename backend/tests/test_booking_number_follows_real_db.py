"""担当の振替・変更の承認をした予約の番号（LINE の受信の番号・ホットペッパーの予約番号）は、生きている新しい予約に付く。

番号は、あとから来るホットペッパーの変更・取消のメールと、LINE の受信のやり直しが、予約を見つけるために使う。
どちらの操作も「前の予約を取消・新しい予約を確定」にするので、番号が前の予約に残ると、あとの知らせが空振りする。
同じ番号の予約は1つの経路に1件だけという決まり（models/reservation.py の一意の索引）もある。

押さえ直しの正解は、予約表でドラッグして担当を変えたときと同じ（docs/line-autopilot/01_正解の一覧.md の F4）。
本物の PostgreSQL を通す。
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest

from app.api.hotpepper import pending_sync
from app.models.reservation import Reservation
from app.services.reservation_service import create_reservation
from tests.test_hotpepper_line_overlap_real_db import NUMBER, _mail
from tests.test_line_change_cancel_real_db import TOKITA, UEDA, _at, _book, _day, _patient, _reservation, clinic
from tests.test_line_robust_real_db import _all
from tests.test_reservation_line_notice_real_db import _call, _set, draft, staff_moves
from tests.test_same_slot_at_once_real_db import _another_patient, _new, _transfer

LINE_NUMBER = "line:mihon-1"
SCHEDULES = "app.api.practitioner_schedules"


# ─── 道具 ───


async def _imported(sessions, day, hhmm: str = "15:00", staff: str = TOKITA) -> int:
    """ホットペッパーのメールから入った予約。"""
    made = await _mail(sessions, day, hhmm, staff=staff)
    assert made["status"] == "created", made
    return made["reservation_id"]


async def _by_line(sessions, ids, day, hhmm: str = "13:00", **values) -> tuple[int, int]:
    """LINE の自動予約で入った予約（受信の番号つき）。(患者さん, 予約) の番号を返す。"""
    _uid, patient_id = await _patient(sessions)
    own = await _book(sessions, patient_id, ids["tokita"], day, hhmm)
    await _set(sessions, own, source_ref=LINE_NUMBER, **values)
    return patient_id, own


async def _numbered(sessions, number: str) -> list[tuple[int, str]]:
    return [(r.id, r.status) for r in await _all(sessions) if r.source_ref == number]


async def _for_the_rpa(sessions) -> list:
    """RPA が「まだ押さえていない予約」として受け取る番号。"""
    async with sessions() as db:
        return [item["id"] for item in await pending_sync(db=db)]


def _held(reservation: Reservation) -> tuple:
    return reservation.hotpepper_synced, reservation.synced_by


async def _change_and_approve(sessions, reservation_id: int, day, start: str, minutes: int = 60) -> int:
    """［変更申請］→［変更承認］。新しい予約の番号を返す。"""
    begin = _at(day, start)
    asked = await _call(sessions, "POST", f"/api/reservations/{reservation_id}/change-request", {
        "new_start_time": begin.isoformat(), "new_end_time": (begin + timedelta(minutes=minutes)).isoformat(),
    })
    assert asked.status_code == 200, asked.text
    approved = await _call(sessions, "POST", f"/api/reservations/{reservation_id}/change-approve")
    assert approved.status_code == 200, approved.text
    return approved.json()["new_reservation_id"]


# ─── 担当の振替 ───


@pytest.mark.asyncio
async def test_transferring_a_line_booking_works_and_moves_its_number():
    """LINE の予約の振替。番号は新しい予約だけに付き、同じ受信がやり直されても、2件目を作らず新しい予約を返す。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        patient_id, own = await _by_line(sessions, ids, day)
        moved = await _transfer(sessions, own, ids["ueda"])
        assert isinstance(moved, dict), moved
        before, after = await _reservation(sessions, own), await _reservation(sessions, moved["id"])
        again = _new(patient_id, ids["tokita"], day, "13:00", channel="LINE")
        again.source_ref = LINE_NUMBER
        async with sessions() as db:
            replayed = await create_reservation(db, again, reject_conflicts=True)
        rows = await _all(sessions, patient_id)

    assert (before.status, before.source_ref) == ("CANCELLED", None)
    assert (after.status, after.channel, after.source_ref) == ("CONFIRMED", "LINE", LINE_NUMBER)
    assert (after.practitioner_id, after.start_time, after.end_time) == (ids["ueda"], before.start_time, before.end_time)
    assert replayed["id"] == moved["id"]
    assert len(rows) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["cancelled", "changed", "created"])
async def test_a_later_hotpepper_mail_finds_the_transferred_booking(later):
    """振り替えたあとの取消・変更のメールは新しい予約に当たる。同じ予約のメールがもう一度来ても、2件目を作らない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        own = await _imported(sessions, day)
        moved = await _transfer(sessions, own, ids["ueda"])
        assert isinstance(moved, dict), moved
        result = await _mail(sessions, day, "17:00" if later == "changed" else "15:00", event=later, staff=UEDA)
        rows = {r.id: r for r in await _all(sessions)}

    assert set(rows) == {own, moved["id"]}
    assert rows[own].status == "CANCELLED" and rows[own].start_time == _at(day, "15:00")
    new = rows[moved["id"]]
    if later == "cancelled":
        assert (result["status"], result["reservation_id"], new.status) == ("cancelled", new.id, "CANCELLED")
    elif later == "changed":
        assert (result["status"], result["reservation_id"], new.status) == ("changed", new.id, "CONFIRMED")
        assert new.start_time == _at(day, "17:00")
    else:
        assert (result["reason"], new.status) == ("duplicate", "CONFIRMED")


@pytest.mark.asyncio
async def test_transferring_twice_keeps_one_number():
    async with clinic() as (sessions, ids):
        own = await _imported(sessions, _day(9))
        second = await _transfer(sessions, own, ids["ueda"])
        third = await _transfer(sessions, second["id"], ids["tokita"])
        numbered = await _numbered(sessions, NUMBER)

    assert numbered == [(third["id"], "CONFIRMED")]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["transfer", "drag"])
@pytest.mark.parametrize("channel", ["LINE", "PHONE", "HOTPEPPER"])
async def test_the_hotpepper_slot_is_taken_again_like_after_a_drag(channel, how):
    """押さえ済みの予約の担当を変えたとき、振替でもドラッグでも、RPA への渡り方が同じ。

    LINE・電話の予約：新しい担当の枠を押さえ直す（1回だけ渡る）。ホットペッパーの予約：あちらの予約そのものなので渡さず、
    押さえ済みのまま。
    """
    async with clinic() as (sessions, ids):
        day = _day(9)
        if channel == "HOTPEPPER":
            own = await _imported(sessions, day, "13:00")
        else:
            _patient_id, own = await _by_line(
                sessions, ids, day, channel=channel, hotpepper_synced=True, synced_by="rpa")
        assert await _for_the_rpa(sessions) == []
        was = _held(await _reservation(sessions, own))
        if how == "transfer":
            moved = await _transfer(sessions, own, ids["ueda"])
            assert isinstance(moved, dict), moved
            now, waiting = moved["id"], moved["id"]
        else:
            await staff_moves(sessions, own, day, "13:00", practitioner_id=ids["ueda"])
            now, waiting = own, f"{own}-2"
        after = await _reservation(sessions, now)
        told = await _for_the_rpa(sessions)

    assert after.practitioner_id == ids["ueda"]
    if channel == "HOTPEPPER":
        assert _held(after) == was and was[0] is True
        assert told == []
    else:
        assert _held(after) == (False, None)
        assert told == [waiting]


@pytest.mark.asyncio
async def test_a_transfer_that_fails_midway_leaves_the_booking_as_it_was():
    """途中で失敗したら、元の予約は確定のまま、番号も押さえ済みの印も備考もそのまま。新しい予約は残らない。"""
    async with clinic() as (sessions, ids):
        own = await _imported(sessions, _day(9))
        before = await _reservation(sessions, own)
        with patch(f"{SCHEDULES}.create_notification", side_effect=RuntimeError("見本の失敗")):
            with pytest.raises(RuntimeError):
                await _transfer(sessions, own, ids["ueda"])
        [after] = await _all(sessions)

    assert after.id == own
    assert (after.status, after.source_ref, after.practitioner_id) == ("CONFIRMED", NUMBER, ids["tokita"])
    assert (_held(after), after.notes) == (_held(before), before.notes)


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["cancelled", "changed"])
async def test_a_mail_that_came_during_the_transfer_reaches_the_new_booking(later):
    """振替を書いている途中に、取消・変更のメールが来た。書き終わりを待ち、番号が移った先の予約に当たる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        own = await _imported(sessions, day)
        writing = asyncio.Event()
        original = __import__(SCHEDULES, fromlist=["create_notification"]).create_notification

        async def slowly(*args, **kwargs):
            writing.set()
            await asyncio.sleep(0.7)
            return await original(*args, **kwargs)

        async def mail():
            await writing.wait()
            return await _mail(sessions, day, "15:00" if later == "cancelled" else "17:00", event=later, staff=UEDA)

        with patch(f"{SCHEDULES}.create_notification", new=slowly):
            moved, _result = await asyncio.wait_for(
                asyncio.gather(_transfer(sessions, own, ids["ueda"]), mail()), 15)
        assert isinstance(moved, dict), moved
        rows = {r.id: r for r in await _all(sessions)}

    assert set(rows) == {own, moved["id"]}
    assert rows[own].status == "CANCELLED"
    if later == "cancelled":
        assert rows[moved["id"]].status == "CANCELLED"
    else:
        assert (rows[moved["id"]].status, rows[moved["id"]].start_time) == ("CONFIRMED", _at(day, "17:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["cancelled", "changed", "created"])
async def test_a_number_left_on_two_rows_by_past_transfers_still_finds_the_living_one(later):
    """電話の予約にメールがひも付いたもの（経路は電話のまま）は、前の作りでも振替ができ、番号が2件に残っている。
    メールは生きている方に当たる（前の作りでは2件見つかって失敗し、取り込みがそこで止まっていた）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        patient_id = await _another_patient(sessions, "記録 太郎")
        gone = await _book(sessions, patient_id, ids["tokita"], day, "15:00")
        alive = await _book(sessions, patient_id, ids["ueda"], day, "15:00")
        await _set(sessions, gone, channel="PHONE", source_ref=NUMBER, status="CANCELLED")
        await _set(sessions, alive, channel="PHONE", source_ref=NUMBER)
        result = await _mail(sessions, day, "17:00" if later == "changed" else "15:00", event=later, staff=UEDA)
        rows = {r.id: r for r in await _all(sessions)}

    assert set(rows) == {gone, alive}
    assert rows[gone].start_time == _at(day, "15:00")
    assert result["status"] == {"cancelled": "cancelled", "changed": "changed", "created": "skipped"}[later]
    assert rows[alive].status == ("CANCELLED" if later == "cancelled" else "CONFIRMED")
    assert rows[alive].start_time == _at(day, "17:00" if later == "changed" else "15:00")


# ─── 変更の承認 ───


@pytest.mark.asyncio
async def test_an_approved_change_of_a_hotpepper_booking_takes_its_number_along():
    """変更の承認でも同じ。番号は新しい予約へ移り、あとの取消のメールが当たる。RPA には渡さない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        own = await _imported(sessions, day)
        was = _held(await _reservation(sessions, own))
        new = await _change_and_approve(sessions, own, day, "17:00")
        numbered = await _numbered(sessions, NUMBER)
        after = await _reservation(sessions, new)
        told = await _for_the_rpa(sessions)
        cancelled = await _mail(sessions, day, "17:00", event="cancelled")
        status = (await _reservation(sessions, new)).status

    assert numbered == [(new, "CONFIRMED")]
    assert (_held(after), told) == (was, [])
    assert (cancelled["reservation_id"], status) == (new, "CANCELLED")


@pytest.mark.asyncio
async def test_an_approved_change_of_a_line_booking_takes_its_number_along():
    async with clinic() as (sessions, ids):
        day = _day(9)
        _patient_id, own = await _by_line(sessions, ids, day, hotpepper_synced=True, synced_by="rpa")
        new = await _change_and_approve(sessions, own, day, "17:00")
        numbered = await _numbered(sessions, LINE_NUMBER)
        told = await _for_the_rpa(sessions)

    assert numbered == [(new, "CONFIRMED")]
    assert told == [new]  # 新しい枠を押さえ直す


# ─── ［LINEで知らせる］（N2） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["transfer", "approve"])
async def test_a_line_booking_that_was_replaced_is_told_from_the_new_one_only(how):
    """番号のついた LINE の予約でも、前の予約からは送れず、新しい予約から「変更しました」と送れる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _patient_id, own = await _by_line(sessions, ids, day)
        if how == "transfer":
            moved = await _transfer(sessions, own, ids["ueda"])
            assert isinstance(moved, dict), moved
            new = moved["id"]
        else:
            new = await _change_and_approve(sessions, own, day, "17:00")
        refused, shown = await draft(sessions, own), await draft(sessions, new)

    assert refused.status_code == 409 and "別の予約" in refused.json()["detail"], refused.text
    assert shown.status_code == 200, shown.text
    assert shown.json()["text"].startswith("ご予約を変更しました。\n")
    assert (UEDA if how == "transfer" else "17:00〜18:00") in shown.json()["text"]
