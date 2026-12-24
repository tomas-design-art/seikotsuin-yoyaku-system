"""同じ枠へほぼ同時に入る予約を1件にする（本物の PostgreSQL・2つの接続を同時に走らせる）。

正解は docs/line-autopilot/01_正解の一覧.md（B1・D9・D15）と 03_場面と言い方の正誤表.md（CD28・CD29）。
負けた側の動きは今の決めのまま：LINE は近い候補、画面は 409、ホットペッパーは取り込んで空いている別の担当へ。

「調べてから書くまでの間」を必ず重ねるため、重なりを調べる関数を包み、2人とも調べ終わるまで待たせる
（_both_look_first）。鍵で待っている側は調べる所まで来ないので、決めた時間で先へ進む。
"""
from __future__ import annotations

import asyncio
import time as time_module
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

from app.api import line
from app.api import practitioner_schedules as schedules_api
from app.api import reservations as reservations_api
from app.api import web_reserve as web_reserve_api
from app.models.menu import HOMEPAGE_MENU_NAME, Menu
from app.models.patient import Patient
from app.models.practitioner import Practitioner
from app.models.reservation import Reservation
from app.models.reservation_series import ReservationSeries
from app.schemas.practitioner_schedule import TransferRequest
from app.schemas.reservation import (
    BulkReservationCreate,
    ReservationCreate,
    ReservationUpdate,
    SeriesBulkEditRequest,
    SeriesExtendRequest,
    SeriesModifyRequest,
)
from app.services import chatbot_service, hold_expiration, slot_guard
from app.services.conflict_detector import ACTIVE_STATUSES
from app.services.reservation_service import (
    create_reservation,
    handle_change_approve,
    handle_change_request,
    reschedule_reservation,
    transition_status,
)
from app.utils.datetime_jst import JST, now_jst
from tests.test_hotpepper_line_overlap_real_db import _mail, _notices
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import (
    TOKITA,
    UEDA,
    _at,
    _book,
    _day,
    _patient,
    _reservation,
    _state,
    clinic,
)
from tests.test_line_robust_real_db import Inbox, _all, _ask_change, _ask_new, _data, _joined, _stamp

# 予約を書く道が、重なりを調べるときに使う名前のある所
SERVICE = "app.services.reservation_service"
SCREEN = "app.api.reservations"
TRANSFER = "app.api.practitioner_schedules"
HOTPEPPER = "app.services.hotpepper_mail"
AUTO_PICK = "app.services.slot_scorer"
_PATIENCE = 1.0  # 相手が鍵で待っているとき、先へ進むまでの秒数


# ─── 道具 ───


@contextmanager
def _both_look_first(*modules: str, parties: int = 2):
    """重なりを調べたあと・書く前で、全員がそろうまで（来なければ _PATIENCE 秒）待たせる。1つの処理が待つのは1回だけ。"""
    everyone_looked = asyncio.Event()
    waited: set[int] = set()

    def held(original):
        async def look(*args, **kwargs):
            found = await original(*args, **kwargs)
            me = id(asyncio.current_task())
            if me not in waited and not everyone_looked.is_set():
                waited.add(me)
                if len(waited) >= parties:
                    everyone_looked.set()
                try:
                    await asyncio.wait_for(everyone_looked.wait(), _PATIENCE)
                except TimeoutError:
                    everyone_looked.set()
            return found

        return look

    with ExitStack() as stack:
        for module in modules:
            stack.enter_context(patch(f"{module}.check_conflict", new=held(import_module(module).check_conflict)))
        yield


async def _result(work) -> int | dict:
    """画面と同じ受け取り方：断られたら状態の番号、通ったら中身。"""
    try:
        return await work
    except HTTPException as error:
        return error.status_code


def _new(patient_id, practitioner_id, day, hhmm: str, minutes: int = 60, channel: str = "PHONE") -> ReservationCreate:
    start = _at(day, hhmm)
    return ReservationCreate(
        patient_id=patient_id, practitioner_id=practitioner_id,
        start_time=start, end_time=start + timedelta(minutes=minutes), channel=channel,
    )


async def _on_screen(sessions, patient_id, practitioner_id, day, hhmm: str, minutes: int = 60):
    """スタッフの予約画面から新しく入れる。"""
    async with sessions() as db:
        return await _result(reservations_api.create_reservation_endpoint(
            _new(patient_id, practitioner_id, day, hhmm, minutes), db=db, x_operator=None,
        ))


async def _by_line(sessions, patient_id, practitioner_id, day, hhmm: str):
    """LINE の自動予約と同じ登録（重なりを調べるのは1回だけ）。"""
    async with sessions() as db:
        return await _result(create_reservation(
            db, _new(patient_id, practitioner_id, day, hhmm, channel="LINE"), reject_conflicts=True,
        ))


async def _move(sessions, reservation_id, practitioner_id, day, hhmm: str, minutes: int = 60):
    async with sessions() as db:
        start = _at(day, hhmm)
        return await _result(reschedule_reservation(
            db, reservation_id, start, start + timedelta(minutes=minutes), practitioner_id,
        ))


async def _another_patient(sessions, name: str = "見本 花子", phone: str | None = None) -> int:
    async with sessions() as db:
        patient = Patient(name=name, phone=phone)
        db.add(patient)
        await db.commit()
        return patient.id


def _hours(reservation: Reservation) -> str:
    return reservation.start_time.astimezone(JST).strftime("%H:%M")


async def _active(sessions, practitioner_id: int | None = None) -> list[Reservation]:
    return [
        r for r in await _all(sessions)
        if r.status in ACTIVE_STATUSES and practitioner_id in (None, r.practitioner_id)
    ]


async def _doubled(sessions) -> list[tuple[int, int]]:
    """同じ担当・同じ患者さんの、時間が重なっている組。"""
    rows = await _active(sessions)
    return [
        (a.id, b.id)
        for i, a in enumerate(rows) for b in rows[i + 1:]
        if a.start_time < b.end_time and b.start_time < a.end_time
        and (a.practitioner_id == b.practitioner_id or (a.patient_id and a.patient_id == b.patient_id))
    ]


async def _slot_locks(db) -> int:
    """いま、どこかの処理が枠の鍵を持っている（待っている）数。"""
    return await db.scalar(text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objsubid = 2 AND classid IN (:a, :b)"
        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    ), {"a": slot_guard.PRACTITIONER_SLOTS, "b": slot_guard.PATIENT_SLOTS})


def _two_servers():
    """受信箱の処理が2つ同時に動いている（サーバーの入れ替わりの間など）。1つの中では1通ずつ処理する。"""

    class NotShared:
        def locked(self) -> bool:
            return False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    return patch("app.api.line._LINE_EVENT_WORKER_LOCK", new=NotShared())


async def _work_at_once(box: Inbox, *others, workers: int = 1) -> list:
    """受信箱の処理と、ほかの処理（画面・ホットペッパーなど）を同時に走らせる。"""
    one_worker = line.process_pending_line_events
    results: list = []

    async def everyone():
        results.extend(await asyncio.gather(*[one_worker(limit=1) for _ in range(workers)], *others))

    with _two_servers(), patch("app.api.line.process_pending_line_events", new=everyone):
        await box.work()
    return results[workers:]


# ─── LINE × LINE・画面・ホットペッパー ───


@pytest.mark.asyncio
async def test_two_line_patients_saying_yes_to_the_same_slot_at_once_get_one_booking():
    """別の患者さん2人が同じ枠の［はい］を同時に押した。入るのは1人だけ。もう1人には近い空きを出す（B1・CD29）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        first, second = await _patient(sessions), await _patient(sessions)
        await _setup(sessions)
        await _book(sessions, None, ids["ueda"], day, "15:00")  # 空いている担当を1人だけにする
        box = Inbox(sessions)
        answers = [(uid, _data(await _ask_new(box, uid, day), "はい")) for uid, _pid in (first, second)]
        before = {uid: len(box.delivered(uid)) for uid, _pid in (first, second)}
        await box.receive(*[box.event(uid, data=yes) for uid, yes in answers])
        with _both_look_first(SERVICE):
            await _work_at_once(box, workers=2)
        booked = {uid: [r for r in await _all(sessions, pid) if r.status == "CONFIRMED"] for uid, pid in (first, second)}
        doubled = await _doubled(sessions)

    assert doubled == []
    winner, loser = sorted(booked, key=lambda uid: -len(booked[uid]))
    assert (len(booked[winner]), len(booked[loser])) == (1, 0)
    assert "確定" in _joined(box.delivered(winner)[before[winner]:])
    told = _joined(box.delivered(loser)[before[loser]:])
    assert told and "確定" not in told, told


@pytest.mark.asyncio
async def test_a_line_yes_and_a_screen_booking_at_once_leave_one():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        other = await _another_patient(sessions)
        await _setup(sessions)
        await _book(sessions, None, ids["ueda"], day, "15:00")
        box = Inbox(sessions)
        yes = _data(await _ask_new(box, uid, day), "はい")
        await box.receive(box.event(uid, data=yes))
        with _both_look_first(SERVICE):
            [screen] = await _work_at_once(box, _on_screen(sessions, other, ids["tokita"], day, "15:00"))
        mine = [r for r in await _all(sessions, patient_id) if r.status == "CONFIRMED"]
        at_three = [r for r in await _active(sessions, ids["tokita"]) if _hours(r) == "15:00"]
        doubled = await _doubled(sessions)

    assert doubled == []
    assert len(at_three) == 1
    # 画面が負けたら 409、LINE が負けたら予約は入らない。どちらか片方だけが通る
    assert (screen == 409) == (len(mine) == 1), (screen, mine)


@pytest.mark.asyncio
async def test_one_line_message_handled_twice_at_once_is_not_told_the_slot_was_taken():
    """同じ1通を2つの処理が同時に登録した。後の側は、先の側が入れた予約をそのまま返す（自分の予約を他人の予約と数えない＝CD29）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        patient_id = await _another_patient(sessions)
        data = _new(patient_id, ids["tokita"], day, "15:00", channel="LINE")
        data.source_ref = "LINE:mihon-1"

        async def register():
            async with sessions() as db:
                return await _result(create_reservation(db, data, reject_conflicts=True))

        with _both_look_first(SERVICE):
            results = await asyncio.gather(register(), register())
        rows = await _active(sessions)

    assert len(rows) == 1
    assert [r["id"] for r in results if isinstance(r, dict)] == [rows[0].id] * 2, results


@pytest.mark.asyncio
async def test_a_line_yes_and_a_hotpepper_mail_at_once_do_not_share_a_practitioner():
    """ホットペッパーは必ず取り込む。先に LINE が入っていれば、空いている別の担当を選び直す。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, _patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        yes = _data(await _ask_new(box, uid, day), "はい")
        await box.receive(box.event(uid, data=yes))
        with _both_look_first(SERVICE, HOTPEPPER):
            [imported] = await _work_at_once(box, _mail(sessions, day, "15:00", name="見本 花子", staff=TOKITA))
        channels = sorted(r.channel for r in await _active(sessions))
        doubled = await _doubled(sessions)

    assert imported["status"] == "created"
    assert "HOTPEPPER" in channels
    assert doubled == []


@pytest.mark.asyncio
async def test_a_hotpepper_mail_waits_for_a_booking_being_written_and_takes_the_other_practitioner():
    """画面の予約を書いている途中（確定の前）にメールが来た。書き終わりを待ち、空いているもう1人へ入る。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        other = await _another_patient(sessions)
        with _both_look_first(SERVICE, HOTPEPPER):
            screen, imported = await asyncio.gather(
                _on_screen(sessions, other, ids["ueda"], day, "15:00"),
                _mail(sessions, day, "15:00", staff=UEDA),
            )
        rows = await _active(sessions)
        doubled = await _doubled(sessions)

    assert imported["status"] == "created"
    assert doubled == []
    assert sum(r.channel == "HOTPEPPER" for r in rows) == 1
    assert (screen == 409) == (len(rows) == 1), (screen, rows)


# ─── 変更 × 新規・変更 × 変更 ───


@pytest.mark.asyncio
async def test_a_line_change_and_a_screen_booking_at_once_leave_one():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        other = await _another_patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        yes = _data(await _ask_change(box, uid, own, day, "16:00"), "はい")
        await box.receive(box.event(uid, data=yes))
        with _both_look_first(SERVICE):
            [screen] = await _work_at_once(box, _on_screen(sessions, other, ids["tokita"], day, "16:00"))
        moved = await _reservation(sessions, own)
        doubled = await _doubled(sessions)

    assert doubled == []
    assert moved.status == "CONFIRMED"
    assert (_hours(moved) == "16:00") == (screen == 409), (_hours(moved), screen)
    assert _hours(moved) in {"13:00", "16:00"}


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["drag", "edit"])
async def test_a_screen_move_and_a_new_booking_at_once_leave_one(how):
    """画面の移動（reschedule）・編集画面（PUT）と、新しい予約。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        mover, other = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        own = await _book(sessions, mover, ids["ueda"], day, "13:00")

        async def edit():
            async with sessions() as db:
                start = _at(day, "16:00")
                return await _result(reservations_api.update_reservation(
                    own, ReservationUpdate(
                        start_time=start, end_time=start + timedelta(minutes=60), practitioner_id=ids["tokita"],
                    ), db=db, x_operator=None,
                ))

        move = edit() if how == "edit" else _move(sessions, own, ids["tokita"], day, "16:00")
        with _both_look_first(SERVICE, SCREEN):
            changed, added = await asyncio.gather(move, _on_screen(sessions, other, ids["tokita"], day, "16:00"))
        doubled = await _doubled(sessions)
        after = await _reservation(sessions, own)

    assert doubled == []
    assert sorted([changed == 409, added == 409]) == [False, True]
    assert (after.practitioner_id, _hours(after)) == (
        (ids["ueda"], "13:00") if changed == 409 else (ids["tokita"], "16:00")
    )


@pytest.mark.asyncio
async def test_two_changes_into_the_same_slot_at_once_leave_one():
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        first = await _book(sessions, a, ids["tokita"], day, "13:00")
        second = await _book(sessions, b, ids["ueda"], day, "14:00")
        with _both_look_first(SERVICE):
            results = await asyncio.gather(
                _move(sessions, first, ids["tokita"], day, "17:00"),
                _move(sessions, second, ids["tokita"], day, "17:00"),
            )
        doubled = await _doubled(sessions)

    assert doubled == []
    assert sorted(r == 409 for r in results) == [False, True]


@pytest.mark.asyncio
async def test_two_changes_into_each_others_slot_at_once_do_not_overlap_or_get_stuck():
    """互いの元の枠へ入れ替える変更。相手がまだ居る枠へは動かさない（今の決め）。行き詰まらず、どちらの予約も残る。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        first = await _book(sessions, a, ids["tokita"], day, "13:00")
        second = await _book(sessions, b, ids["ueda"], day, "16:00")
        with _both_look_first(SERVICE):
            results = await asyncio.wait_for(asyncio.gather(
                _move(sessions, first, ids["ueda"], day, "16:00"),
                _move(sessions, second, ids["tokita"], day, "13:00"),
            ), 10)
        rows = await _active(sessions)
        doubled = await _doubled(sessions)

    assert doubled == []
    assert {r.id for r in rows} == {first, second}
    assert results == [409, 409]


@pytest.mark.asyncio
async def test_two_edits_of_one_booking_at_once_do_not_mix_into_an_unchecked_slot():
    """同じ予約を2人が同時に動かした（片方は担当だけ、片方は時刻だけ）。混ざった先が、埋まっている枠になってはいけない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        own = await _book(sessions, a, ids["tokita"], day, "13:00")
        await _book(sessions, b, ids["ueda"], day, "17:00")

        async def edit(**fields):
            async with sessions() as db:
                return await _result(reservations_api.update_reservation(
                    own, ReservationUpdate(**fields), db=db, x_operator=None,
                ))

        start = _at(day, "17:00")
        with _both_look_first(SCREEN):
            await asyncio.gather(
                edit(practitioner_id=ids["ueda"]),
                edit(start_time=start, end_time=start + timedelta(minutes=60)),
            )
        doubled = await _doubled(sessions)

    assert doubled == []


@pytest.mark.asyncio
async def test_an_edit_that_waited_while_the_booking_changed_practitioner_waits_for_the_new_one_too():
    """時刻だけを動かす側が鍵を待つ間に、予約が別の担当へ移った。移った先の担当の枠も押さえ直してから調べる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        own = await _book(sessions, a, ids["tokita"], day, "13:00")
        start = _at(day, "17:00")
        end = start + timedelta(minutes=60)

        async def edit_the_time():
            async with sessions() as db:
                return await _result(reservations_api.update_reservation(
                    own, ReservationUpdate(start_time=start, end_time=end), db=db, x_operator=None,
                ))

        async with sessions() as moving, sessions() as booking:
            # 移る先の担当の枠へ、別の処理が書いている途中
            await slot_guard.lock_booking_slots(booking, practitioner_ids=[ids["ueda"]], patient_ids=[b])
            booking.add(Reservation(
                patient_id=b, practitioner_id=ids["ueda"], start_time=start, end_time=end,
                status="CONFIRMED", channel="PHONE",
            ))
            await booking.flush()
            await slot_guard.lock_booking_slots(moving, practitioner_ids=[ids["tokita"]])
            (await moving.get(Reservation, own)).practitioner_id = ids["ueda"]
            await moving.flush()
            edit = asyncio.create_task(edit_the_time())
            await asyncio.sleep(0.5)  # 元の担当の鍵を待っている
            await moving.commit()
            await asyncio.sleep(0.5)
            await booking.commit()
            answer = await asyncio.wait_for(edit, 10)
        doubled = await _doubled(sessions)

    assert answer == 409
    assert doubled == []


# ─── 重ならない2件・違う担当 ───


@pytest.mark.asyncio
async def test_two_bookings_side_by_side_with_one_practitioner_both_go_in():
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        with _both_look_first(SERVICE):
            results = await asyncio.gather(
                _on_screen(sessions, a, ids["tokita"], day, "15:00"),
                _on_screen(sessions, b, ids["tokita"], day, "16:00"),
            )
        hours = sorted(_hours(r) for r in await _active(sessions, ids["tokita"]))

    assert all(isinstance(r, dict) for r in results), results
    assert hours == ["15:00", "16:00"]


@pytest.mark.asyncio
async def test_a_booking_with_another_practitioner_does_not_wait():
    """1人の担当の枠を書いている途中でも、違う担当・違う患者さんの予約は待たない。同じ担当の予約は待つ。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        async with sessions() as writing:
            await slot_guard.lock_booking_slots(writing, practitioner_ids=[ids["tokita"]])
            free = await asyncio.wait_for(_on_screen(sessions, a, ids["ueda"], day, "15:00"), 5)
            waiting = asyncio.create_task(_on_screen(sessions, b, ids["tokita"], day, "15:00"))
            await asyncio.sleep(0.5)
            still_waiting = not waiting.done()
            await writing.commit()
        same = await asyncio.wait_for(waiting, 5)

    assert isinstance(free, dict) and isinstance(same, dict)
    assert still_waiting


# ─── 同じ患者さんの重なり ───


@pytest.mark.asyncio
async def test_one_patient_booked_with_two_practitioners_at_once_gets_one():
    """同じ患者さんを、2つの画面から同じ時間の別の担当へ同時に入れた。1件だけ（手入力は患者さんの重なりを断る）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        patient_id = await _another_patient(sessions)
        with _both_look_first(SERVICE):
            results = await asyncio.gather(
                _on_screen(sessions, patient_id, ids["tokita"], day, "15:00"),
                _on_screen(sessions, patient_id, ids["ueda"], day, "15:30"),
            )
        rows = await _active(sessions)

    assert len(rows) == 1
    assert sorted(r == 409 for r in results) == [False, True]


@pytest.mark.asyncio
async def test_a_patient_moved_while_being_booked_elsewhere_does_not_overlap():
    """新しい予約の側は、同時に動かしている最中の同じ患者さんの予約も見て断る。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        patient_id = await _another_patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        async with sessions() as moving:
            start = _at(day, "16:00")
            held = asyncio.Event()

            async def slow_notice(*_args, **_kwargs):
                held.set()
                await asyncio.sleep(0.5)  # 書いたあと・確定の前

            with patch(f"{SERVICE}.create_notification", new=slow_notice):
                move = asyncio.create_task(reschedule_reservation(
                    moving, own, start, start + timedelta(minutes=60), ids["tokita"],
                ))
                await held.wait()
                added = await _on_screen(sessions, patient_id, ids["ueda"], day, "16:00")
                await move
        doubled = await _doubled(sessions)

    assert added == 409
    assert doubled == []


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["hotpepper", "chatbot"])
async def test_a_screen_booking_sees_the_same_patient_being_booked_automatically(door):
    """患者さんの重なりを見ない道（ホットペッパー・チャット）が書いている途中の予約も、画面の側は見て断る。

    画面の側は、自動では選ばれない（非表示の）担当へ入れるので、担当の鍵では待たない。
    """
    async with clinic() as (sessions, ids):
        day = _day(9)
        menu_id = await _homepage_menu(sessions)
        patient_id = await _another_patient(sessions, "見本 花子", "09000000002")
        async with sessions() as db:
            hidden = Practitioner(name="見本 非表示", role="施術者", display_order=3, is_visible=False)
            db.add(hidden)
            await db.commit()
        written = asyncio.Event()

        async def slow_notice(*_args, **_kwargs):
            written.set()
            await asyncio.sleep(0.5)  # 書いたあと・確定の前

        module = HOTPEPPER if door == "hotpepper" else "app.services.chatbot_service"
        with patch(f"{module}.create_notification", new=slow_notice):
            booking = asyncio.create_task(
                _mail(sessions, day, "15:00", name="見本 花子") if door == "hotpepper"
                else _chatbot(sessions, "見本 花子", day, "15:00", "09000000002", menu_id)
            )
            await asyncio.wait_for(written.wait(), 10)
            added = await _on_screen(sessions, patient_id, hidden.id, day, "15:30")
            await booking
        rows = await _active(sessions)

    assert [r.patient_id for r in rows] == [patient_id]
    assert added == 409


# ─── まとめての予約 ───


def _weekly(patient_id, practitioner_id, day, hhmm="15:00", count=2, channel="PHONE") -> BulkReservationCreate:
    return BulkReservationCreate(
        patient_id=patient_id, practitioner_id=practitioner_id, start_time=hhmm, duration_minutes=60,
        channel=channel, frequency="weekly", start_date=day, count=count,
    )


async def _bulk(sessions, data):
    async with sessions() as db:
        return await _result(reservations_api.bulk_create_reservations(data, db=db, x_operator=None))


def _holiday(day) -> bool:
    import holidays

    return day in holidays.Japan()


def _plain_weeks():
    """5週続けて祝日でない曜日の、最初の日。"""
    offset = 9
    while any(_holiday(_day(offset) + timedelta(days=7 * week)) for week in range(5)):
        offset += 1
    return _day(offset)


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["PHONE", "LINE"])
async def test_a_series_and_a_new_booking_at_once_leave_one(channel):
    """繰り返しの予約。取れなかった日は、理由の文（文字）つきで飛ばす。"""
    async with clinic() as (sessions, ids):
        day = _plain_weeks()
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        with _both_look_first(SCREEN, SERVICE):
            series, added = await asyncio.gather(
                _bulk(sessions, _weekly(a, ids["tokita"], day, channel=channel)),
                _on_screen(sessions, b, ids["tokita"], day, "15:00"),
            )
        rows = await _active(sessions)
        doubled = await _doubled(sessions)

    assert doubled == []
    lost = [s for s in series.skipped]
    assert series.created_count + len(lost) == 2
    assert (added == 409) == (lost == [])
    assert all(isinstance(s["reason"], str) and "ダブルブッキング" in s["reason"] for s in lost), lost
    assert {r.series_id for r in rows if r.patient_id == a} == {series.series_id}


async def _series_of(sessions, patient_id, practitioner_id, day, count=2) -> int:
    """LINE の繰り返し予約（1日分につき重なりを調べるのは、まとめての画面で1回・登録で1回）。"""
    made = await _bulk(sessions, _weekly(patient_id, practitioner_id, day, count=count, channel="LINE"))
    assert made.created_count == count, made
    return made.series_id


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["extend", "modify", "edit"])
async def test_changing_a_series_and_a_new_booking_at_once_leave_one(how):
    async with clinic() as (sessions, ids):
        day = _plain_weeks()
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        series_id = await _series_of(sessions, a, ids["tokita"], day, count=1)
        anchor = (await _all(sessions, a))[0].id

        async def change():
            async with sessions() as db:
                if how == "extend":
                    return await _result(reservations_api.extend_series(
                        series_id, SeriesExtendRequest(count=1), db=db, x_operator=None))
                if how == "modify":
                    return await _result(reservations_api.modify_series(
                        series_id, SeriesModifyRequest(start_time="17:00", count=5), db=db, x_operator=None))
                return await _result(reservations_api.edit_series_from_reservation(
                    series_id, anchor, SeriesBulkEditRequest(start_time="17:00"), db=db, x_operator=None))

        # 直したあとに入る枠を、先に同じ決まりで計算しておく（作り直しは「今日と同じ曜日」から始まる）
        if how == "extend":
            target, hhmm = day + timedelta(days=7), "15:00"
        elif how == "edit":
            target, hhmm = day, "17:00"
        else:
            weeks = [now_jst().date() + timedelta(days=7 * n) for n in range(1, 6)]
            target, hhmm = next(week for week in weeks if not _holiday(week)), "17:00"
        # 続き・作り直しは登録（SERVICE）の直前、まとめての変更は画面側（SCREEN）の確かめの直後が、最後のすき間
        with _both_look_first(SERVICE, *([SCREEN] if how == "edit" else [])):
            changed, added = await asyncio.gather(change(), _by_line(sessions, b, ids["tokita"], target, hhmm))
        rows = await _active(sessions)
        doubled = await _doubled(sessions)

    assert doubled == []
    at_target = [r for r in rows if r.start_time == _at(target, hhmm)]
    assert len(at_target) == 1, (changed, added)
    assert (added == 409) == (at_target[0].patient_id == a)


@pytest.mark.asyncio
async def test_a_series_does_not_hold_a_changed_row_while_waiting_for_the_next_day():
    """まとめての予約が1日分ごとに確定し、次の日の鍵を待つ間に、前の日の行をつかんだままにしない。"""
    async with clinic() as (sessions, ids):
        day = _plain_weeks()
        a = await _another_patient(sessions, "見本 次郎")
        seen: list[int | None] = []
        original = slot_guard.lock_booking_slots

        async def watched(db, **kwargs):
            seen.append(len(db.dirty))
            return await original(db, **kwargs)

        with patch(f"{SCREEN}.lock_booking_slots", new=watched):
            await _series_of(sessions, a, ids["tokita"], day, count=3)

    assert seen == [0, 0, 0, 0]  # シリーズの行を書く前に1回・1日分ごとに1回


# ─── 担当の振替・変更の申請（確保） ───


async def _transfer(sessions, reservation_id, practitioner_id):
    async with sessions() as db:
        return await _result(schedules_api.transfer_reservation(
            reservation_id, TransferRequest(new_practitioner_id=practitioner_id), db=db, _auth={},
        ))


@pytest.mark.asyncio
async def test_a_transfer_into_a_booked_slot_is_refused_and_the_booking_stays():
    """画面が「予約あり」と出している担当へは振り替えない（一覧を開いたあとに埋まったとき）。元の予約はそのまま。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        own = await _book(sessions, a, ids["ueda"], day, "15:00")
        await _book(sessions, b, ids["tokita"], day, "15:30")
        refused = await _transfer(sessions, own, ids["tokita"])
        after = await _reservation(sessions, own)
        doubled = await _doubled(sessions)

    assert refused == 409
    assert (after.status, after.practitioner_id) == ("CONFIRMED", ids["ueda"])
    assert doubled == []


@pytest.mark.asyncio
@pytest.mark.parametrize("against", ["new_booking", "same_transfer"])
async def test_a_transfer_at_once_leaves_one(against):
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        async with sessions() as db:
            db.add(Reservation(
                patient_id=a, practitioner_id=ids["ueda"], start_time=_at(day, "15:00"), end_time=_at(day, "16:00"),
                status="CONFIRMED", channel="PHONE",
            ))
            await db.commit()
        own = (await _all(sessions, a))[0].id
        other = (
            _transfer(sessions, own, ids["tokita"]) if against == "same_transfer"
            else _by_line(sessions, b, ids["tokita"], day, "15:00")
        )
        with _both_look_first(SERVICE, TRANSFER):
            results = await asyncio.gather(_transfer(sessions, own, ids["tokita"]), other)
        rows = await _active(sessions)
        doubled = await _doubled(sessions)

    assert doubled == []
    assert sorted(isinstance(r, dict) for r in results) == [False, True], results
    if against == "same_transfer":
        assert 400 in results  # 2回目は「この予約は既に終了しています」（今の文のまま）
        assert len(rows) == 1


async def _request_change(sessions, reservation_id, practitioner_id, day, hhmm):
    async with sessions() as db:
        start = _at(day, hhmm)
        return await _result(handle_change_request(
            db, reservation_id, start, start + timedelta(minutes=60), practitioner_id,
        ))


@pytest.mark.asyncio
async def test_a_change_request_does_not_hold_a_booked_slot():
    """変更の申請は、変更先を確保する。すでに埋まっている枠は確保しない（409・元の予約は確定のまま）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        own = await _book(sessions, a, ids["tokita"], day, "13:00")
        await _book(sessions, b, ids["tokita"], day, "16:00")
        refused = await _request_change(sessions, own, None, day, "16:00")
        half_an_hour = await _request_change(sessions, own, None, day, "13:30")  # 自分とだけ重なる
        doubled = [
            r for r in await _active(sessions, ids["tokita"]) if _hours(r) == "16:00"
        ]

    assert refused == 409
    assert isinstance(half_an_hour, dict)
    assert len(doubled) == 1


@pytest.mark.asyncio
async def test_a_change_request_and_a_new_booking_at_once_leave_one():
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        own = await _book(sessions, a, ids["tokita"], day, "13:00")
        with _both_look_first(SERVICE):
            results = await asyncio.gather(
                _request_change(sessions, own, None, day, "16:00"),
                _by_line(sessions, b, ids["tokita"], day, "16:00"),
            )
        doubled = await _doubled(sessions)

    assert doubled == []
    assert sorted(r == 409 for r in results) == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["approve", "confirm"])
async def test_a_hold_that_expired_meanwhile_is_not_confirmed_over_the_next_booking(how):
    """確保の期限が切れて別の予約が入った枠を、期限が切れる前に読んだ値で確定しない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        own = await _book(sessions, a, ids["tokita"], day, "13:00")
        asked = await _request_change(sessions, own, None, day, "16:00")
        hold_id = asked["hold_reservation"]["id"]

        async def someone_else_takes_the_slot():
            async with sessions() as db:
                (await db.get(Reservation, hold_id)).hold_expires_at = now_jst() - timedelta(minutes=1)
                await db.commit()
            with patch("app.services.hold_expiration.async_session", sessions):
                await hold_expiration.expire_holds()
            assert isinstance(await _on_screen(sessions, b, ids["tokita"], day, "16:00"), dict)

        async with sessions() as late:
            read, left = late.execute, {"approve": 2, "confirm": 1}[how]  # 確保を読むのは、承認は2つ目・確定は1つ目

            async def execute(*args, **kwargs):
                nonlocal left
                found = await read(*args, **kwargs)
                left -= 1
                if left == 0:
                    await someone_else_takes_the_slot()  # 確保を読んだすぐあと
                return found

            with patch.object(late, "execute", new=execute):
                if how == "approve":
                    await _result(handle_change_approve(late, own))
                else:
                    await _result(transition_status(late, hold_id, "CONFIRMED"))
                    await late.commit()
        doubled = await _doubled(sessions)
        async with sessions() as db:
            hold = await db.get(Reservation, hold_id)

    assert left <= 0
    assert doubled == []
    assert hold.status == "EXPIRED"


# ─── ホームページ・チャットボット ───


async def _homepage(sessions, name, day, hhmm, phone):
    async with sessions() as db:
        return await _result(web_reserve_api.web_reserve(web_reserve_api.WebReserveRequest(
            name=name, phone=phone, desired_datetime=f"{day.isoformat()}T{hhmm}",
        ), db=db))


async def _chatbot(sessions, name, day, hhmm, phone, menu_id):
    async with sessions() as db:
        return await chatbot_service.tool_create_reservation(db, name, phone, day.isoformat(), hhmm, menu_id, 60)


async def _homepage_menu(sessions) -> int:
    async with sessions() as db:
        menu = Menu(name=HOMEPAGE_MENU_NAME, duration_minutes=60, is_active=True)
        db.add(menu)
        await db.commit()
        return menu.id


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["homepage", "chatbot"])
async def test_two_bookings_with_an_automatic_practitioner_at_once_take_two_practitioners(door):
    """担当を自動で選ぶ道。同時に来た2人が同じ担当に選ばれず、空いているもう1人へ入る。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        menu_id = await _homepage_menu(sessions)
        for name, phone in (("見本 次郎", "09000000001"), ("見本 花子", "09000000002")):
            await _another_patient(sessions, name, phone)

        def ask(name, phone):
            if door == "homepage":
                return _homepage(sessions, name, day, "15:00", phone)
            return _chatbot(sessions, name, day, "15:00", phone, menu_id)

        with _both_look_first(AUTO_PICK):
            await asyncio.gather(ask("見本 次郎", "09000000001"), ask("見本 花子", "09000000002"))
        rows = await _active(sessions)
        doubled = await _doubled(sessions)

    assert doubled == []
    assert {r.practitioner_id for r in rows} == {ids["tokita"], ids["ueda"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["homepage", "chatbot"])
async def test_an_automatic_booking_that_loses_the_last_seat_answers_as_usual_and_leaves_nothing(door):
    """最後の1枠を、ほかの処理が書いている途中に来た。書き終わりを待ち、今までと同じ「空きがない」と答える。

    予約も、作りかけの患者さんも残さない。答えを作る間（チャットは Gemini を呼ぶ）、枠の鍵を持たない。
    """
    async with clinic() as (sessions, ids):
        day = _day(9)
        menu_id = await _homepage_menu(sessions)
        other = await _another_patient(sessions)
        await _book(sessions, None, ids["ueda"], day, "15:00")
        async with sessions() as writing, sessions() as asking:
            await slot_guard.lock_booking_slots(writing, practitioner_ids=[ids["tokita"]], patient_ids=[other])
            writing.add(Reservation(
                patient_id=other, practitioner_id=ids["tokita"], start_time=_at(day, "15:00"),
                end_time=_at(day, "16:00"), status="CONFIRMED", channel="PHONE",
            ))
            await writing.flush()
            ask = (
                web_reserve_api.web_reserve(web_reserve_api.WebReserveRequest(
                    name="見本 次郎", phone="09000000001", desired_datetime=f"{day.isoformat()}T15:00",
                ), db=asking)
                if door == "homepage" else
                chatbot_service.tool_create_reservation(
                    asking, "見本 次郎", "09000000001", day.isoformat(), "15:00", menu_id, 60)
            )
            answer = asyncio.create_task(ask)
            await asyncio.sleep(0.5)
            await writing.commit()
            result = await asyncio.wait_for(answer, 10)
            held = await _slot_locks(asking)
            await asking.commit()
        rows = await _active(sessions, ids["tokita"])
        async with sessions() as db:
            names = (await db.execute(select(Patient.name))).scalars().all()

    if door == "homepage":
        assert result.status == "conflict" and result.alternatives
    else:
        assert result == {"success": False, "error": "指定の日時に空いている施術者がいません"}
    assert held == 0
    assert len(rows) == 1
    assert "見本 次郎" not in names


# ─── ホットペッパーの変更 ───


@pytest.mark.asyncio
async def test_a_hotpepper_change_does_not_count_the_booking_itself():
    """ホットペッパーの変更メール。動かす予約そのものを「埋まっている」と数えて、別の担当へ移さない（D9）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        made = await _mail(sessions, day, "15:00", staff=TOKITA)
        await _mail(sessions, day, "15:30", event="changed", staff=TOKITA)
        after = await _reservation(sessions, made["reservation_id"])
        notices = await _notices(sessions)

    assert (after.practitioner_id, _hours(after)) == (ids["tokita"], "15:30")
    assert "空きがない" not in after.notes
    assert "hotpepper_conflict" not in notices


@pytest.mark.asyncio
async def test_a_hotpepper_change_and_a_new_booking_at_once_do_not_share_a_practitioner():
    async with clinic() as (sessions, ids):
        day = _day(9)
        other = await _another_patient(sessions)
        made = await _mail(sessions, day, "13:00", staff=TOKITA)
        with _both_look_first(SERVICE, HOTPEPPER):
            changed, added = await asyncio.gather(
                _mail(sessions, day, "16:00", event="changed", staff=TOKITA),
                _by_line(sessions, other, ids["tokita"], day, "16:00"),
            )
        after = await _reservation(sessions, made["reservation_id"])
        doubled = await _doubled(sessions)

    assert changed["status"] == "changed"
    assert _hours(after) == "16:00"
    assert doubled == []
    assert (added == 409) == (after.practitioner_id == ids["tokita"])


# ─── 鍵の持ち方 ───


@pytest.mark.asyncio
async def test_a_refused_booking_lets_go_of_the_slots_at_once():
    """断ったら、その場で鍵を放す。LINE はこのあと同じ接続のまま、近い候補の文を作って送る。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        a, b = await _another_patient(sessions, "見本 次郎"), await _another_patient(sessions)
        await _book(sessions, a, ids["tokita"], day, "15:00")
        own = await _book(sessions, b, ids["tokita"], day, "13:00")
        start = _at(day, "15:00")
        async with sessions() as db:
            with pytest.raises(HTTPException):
                await create_reservation(
                    db, _new(b, ids["tokita"], day, "15:00", channel="LINE"), reject_conflicts=True,
                )
            after_new = await _slot_locks(db)
            with pytest.raises(HTTPException):
                await reschedule_reservation(db, own, start, start + timedelta(minutes=60), ids["tokita"])
            after_change = await _slot_locks(db)

    assert (after_new, after_change) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["new", "change"])
async def test_no_slot_is_held_while_answering_on_line(what):
    """［はい］のときに枠が埋まっていた。近い候補を作って送る間（Gemini・LINE への呼び出し）、枠の鍵を持たない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        other = await _another_patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        if what == "new":
            await _book(sessions, None, ids["ueda"], day, "15:00")
            yes = _data(await _ask_new(box, uid, day), "はい")
        else:
            own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
            yes = _data(await _ask_change(box, uid, own, day, "15:00"), "はい")
        assert isinstance(await _on_screen(sessions, other, ids["tokita"], day, "15:00"), dict)
        held: list[int] = []
        post = box._post

        async def watched(client, url, **kwargs):
            async with sessions() as db:
                held.append(await _slot_locks(db))
            return await post(client, url, **kwargs)

        with patch.object(box, "_post", new=watched):
            sent = await box.tap(uid, yes)
        doubled = await _doubled(sessions)

    assert sent and held and set(held) == {0}
    assert doubled == []
    assert _stamp(day, "15:00") not in _joined(sent) or "確定" not in _joined(sent)


@pytest.mark.asyncio
async def test_taking_two_practitioners_in_either_order_never_gets_stuck():
    """担当2人・患者さん2人の鍵を、逆の順で頼んだ2つの処理が同時に取る。20回くり返して行き詰まらない。"""
    async with clinic() as (sessions, ids):
        pair = [ids["tokita"], ids["ueda"]]

        async def take(order):
            async with sessions() as db:
                await slot_guard.lock_booking_slots(db, practitioner_ids=order, patient_ids=order)
                await asyncio.sleep(0)
                await db.commit()

        for _ in range(20):
            await asyncio.wait_for(asyncio.gather(take(pair), take(pair[::-1]), take(pair), take(pair[::-1])), 10)


@pytest.mark.asyncio
async def test_twenty_rounds_of_everything_at_once_never_overlap_or_get_stuck():
    """入れ替えの変更2件・画面の新しい予約・LINE の新しい予約・ホットペッパーのメールを、同じ時間へ同時に。20回。

    ホットペッパーは必ず取り込む決めなので、全員埋まっているときだけ重なる。その組は、注記つきのホットペッパーに限る。
    """
    async with clinic() as (sessions, ids):
        day = _day(9)
        patients = [await _another_patient(sessions, f"見本 {n}") for n in ("一", "二", "三", "四")]
        started = time_module.monotonic()
        for turn in range(20):
            async with sessions() as db:
                await db.execute(text("DELETE FROM notification_log"))
                await db.execute(text("DELETE FROM reservations"))
                await db.commit()
            first = await _book(sessions, patients[0], ids["tokita"], day, "13:00")
            second = await _book(sessions, patients[1], ids["ueda"], day, "13:00")

            jobs = [
                _move(sessions, first, ids["ueda"], day, "16:00"),
                _move(sessions, second, ids["tokita"], day, "16:00"),
                _on_screen(sessions, patients[2], ids["tokita"], day, "16:00"),
                _by_line(sessions, patients[3], ids["ueda"], day, "16:00"),
                _mail(sessions, day, "16:00", name="見本 五", number=f"BE{turn:08d}"),
            ]
            shift = turn % len(jobs)
            order = list(range(shift, len(jobs))) + list(range(shift))
            results = await asyncio.wait_for(asyncio.gather(*[jobs[i] for i in order]), 20)
            assert all(isinstance(r, dict) or r == 409 for r in results), results
            rows = {r.id: r for r in await _active(sessions)}
            for a, b in await _doubled(sessions):
                mail = [rows[i] for i in (a, b) if rows[i].channel == "HOTPEPPER"]
                assert mail and "全員の空き判定が取れず" in mail[0].notes, (turn, a, b)
            assert sum(r.channel == "HOTPEPPER" for r in rows.values()) == 1
        elapsed = time_module.monotonic() - started

    assert elapsed < 120


@pytest.mark.asyncio
async def test_series_rows_exist_for_the_tests_above():
    """上のまとめての予約のテストが、本当にシリーズを通っていることの確かめ。"""
    async with clinic() as (sessions, ids):
        day = _plain_weeks()
        a = await _another_patient(sessions)
        series_id = await _series_of(sessions, a, ids["tokita"], day)
        async with sessions() as db:
            series = await db.get(ReservationSeries, series_id)

    assert series.total_created == 2
