"""LINE自動予約：1通を処理している最中に、スタッフが自動の返事を止めた・患者さんの行が変わったとき（A12・CD65）。

オーナーの判断 2026-12-23（docs/line-autopilot/01_正解の一覧.md の A12、03 の CD65）：止めた人には何もしない。
止めたかどうかを処理の始めにだけ見ると、AI が文を読んでいる数秒のあいだに止めた1通が、止めたあとに予約を入れる・動かす・
取り消す。予約を書く直前にもう一度確かめることを、本物の PostgreSQL で固定する。
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from app.api import line
from app.models.line_webhook_event import LineWebhookEvent
from app.models.notification_log import NotificationLog
from app.models.reservation import Reservation
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import _BASE_PARSE, YES, _book, _buttons, _day, _patient, _set_state, clinic
from tests.test_line_staff_stop_real_db import (
    RESUME,
    STOP,
    Outside,
    _ask_new_booking,
    _rows,
    _saved_state,
    _webhook,
    deliver,
    event,
    outside_world,
    staff_screen,
)



async def press(sessions, patient_id: int, button: str) -> dict:
    """スタッフが画面のボタンを押す。client.post は、LINE への通信の差し替えに取られるので使わない。"""
    async with staff_screen(sessions) as client:
        response = await client.request("POST", f"/api/patients/{patient_id}/{button}")
    assert response.status_code == 200 and response.json()["id"] == patient_id, response.text
    return response.json()


ROUTES = pytest.mark.parametrize("rollout", ["legacy", "autopilot"])


async def _deliver_and_press_midway(sessions, patient_id: int, one: dict, *, rollout: str, button: str = STOP) -> Outside:
    """1通を処理していて、AI が文を読んでいる最中に、スタッフがボタンを押す。"""
    pressed = []

    async def reading(*_args, **_kwargs):
        if not pressed:
            pressed.append(await asyncio.wait_for(press(sessions, patient_id, button), timeout=10))
        return {**_BASE_PARSE, **YES}

    async with outside_world(sessions, rollout) as world:
        with patch("app.api.line.parse_line_message", new=reading):
            await _webhook(sessions, one)
            await line.process_pending_line_events()
    assert pressed, "処理の途中で押せていない（確かめが空振りしている）"
    return world


async def _ask_picked_candidate(sessions, uid: str, ids: dict, day) -> None:
    """15時が埋まっていて候補を出し、1つ目のボタンを押して「お取りしてよろしいですか？」まで。"""
    for practitioner in ids.values():
        await _book(sessions, None, practitioner, day, "15:00")
    offered = await deliver(
        sessions, event(uid, "text", f"{day.month}/{day.day}の15時から予約したいです"), rollout="autopilot",
        parse={"intent": "new", "date": day.isoformat(), "time": "15:00"},
    )
    pick = next(button["data"] for button in _buttons(offered.sent) if "action=pick" in str(button.get("data")))
    await deliver(sessions, event(uid, "button", pick), rollout="autopilot")
    assert (await _saved_state(sessions, uid))[0] == "autopilot_slot_confirm"


async def _ask_to_cancel(sessions, uid: str) -> None:
    await deliver(sessions, event(uid, "text", "予約をキャンセルしたいです"), rollout="autopilot", parse={"intent": "cancel"})
    assert (await _saved_state(sessions, uid))[0] == "autopilot_cancel_confirm"


async def _ask_to_move(sessions, uid: str, day) -> None:
    await deliver(
        sessions, event(uid, "text", "予約を16時に変更したいです"), rollout="autopilot",
        parse={"intent": "change", "date": day.isoformat(), "time": "16:00"},
    )
    assert (await _saved_state(sessions, uid))[0] == "autopilot_change_confirm"


@ROUTES
@pytest.mark.parametrize("asked", ["book", "pick", "move", "cancel"])
@pytest.mark.asyncio
async def test_a_yes_being_handled_when_the_staff_stops_does_not_touch_reservations(asked, rollout):
    """確認への「はい」を処理している最中に止めた：予約は入らない・動かない・消えない。返事も知らせも出さない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        if asked == "book":
            await _ask_new_booking(sessions, uid, day)
        elif asked == "pick":
            await _ask_picked_candidate(sessions, uid, ids, day)
        else:
            await _book(sessions, patient_id, ids["tokita"], day, "13:00")
            await (_ask_to_cancel(sessions, uid) if asked == "cancel" else _ask_to_move(sessions, uid, day))
        before = [(row.status, row.start_time) for row in await _rows(sessions, Reservation)]
        world = await _deliver_and_press_midway(sessions, patient_id, event(uid, "text", "はい"), rollout=rollout)
        reservations = [(row.status, row.start_time) for row in await _rows(sessions, Reservation)]
        notices = await _rows(sessions, NotificationLog)
        await press(sessions, patient_id, RESUME)
        mode, context = await _saved_state(sessions, uid)
        inbox = [record.status for record in await _rows(sessions, LineWebhookEvent)]

    assert reservations == before, world.text
    assert world.sent == [], world.text
    assert notices == []
    assert set(inbox) == {"done"}, "止めた1通を、失敗としてやり直しに回している"
    assert mode == "idle" and not context.get("draft"), "動かしたあとに、前の確認が残っている"


@ROUTES
@pytest.mark.asyncio
async def test_the_same_yes_books_when_the_staff_does_not_stop(rollout):
    """上の確かめが空振りしていないこと：止めなければ、同じ「はい」で予約が入り、返事をする。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        await _setup(sessions)
        await _ask_new_booking(sessions, uid, _day(9))
        world = await deliver(sessions, event(uid, "text", "はい"), rollout=rollout, parse=YES)
        booked = await _rows(sessions, Reservation)

    assert [row.status for row in booked] == ["CONFIRMED"], world.text
    assert world.sent


@pytest.mark.asyncio
async def test_unlinking_while_a_message_is_handled_waits_and_leaves_nothing_behind():
    """処理している最中に連携を外す：その1通が終わるのを待ってから外す。外したあとに会話も予約の動きも残らない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        await _set_state(sessions, uid, "idle", {})
        unlinking = []

        async def reading(*_args, **_kwargs):
            unlinking.append(asyncio.create_task(press(sessions, patient_id, "line-unlink")))
            await asyncio.sleep(0.5)
            assert not unlinking[0].done()
            return {**_BASE_PARSE, "intent": "cancel"}

        async with outside_world(sessions, "autopilot") as world:
            with patch("app.api.line.parse_line_message", new=reading):
                await _webhook(sessions, event(uid, "text", "予約をキャンセルしたいです"))
                await line.process_pending_line_events()
            shown = await asyncio.wait_for(unlinking[0], timeout=10)
        mode, _context = await _saved_state(sessions, uid)
        late = await deliver(sessions, event(uid, "text", "はい"), rollout="autopilot", parse=YES)
        statuses = {row.id: row.status for row in await _rows(sessions, Reservation)}

    assert world.sent and shown["line_linked"] is False
    assert mode is None and late.parsed == 0
    # 外したあとの「はい」は、つながっていない人の1通として受ける（A15）。前の患者さんの確認への返事とは読まない
    assert "自動受付です" in late.text and "電話番号" in late.text, late.text
    assert statuses == {own: "CONFIRMED"}
