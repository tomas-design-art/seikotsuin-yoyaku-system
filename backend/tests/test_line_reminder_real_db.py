"""予約の前の日の17時ごろ、LINE自動予約の患者さんに自動で送るリマインド（正解 N3・N4・02_穴の一覧「リマインド」）。

オーナーの判断 2026-12-31：
  - 公開（A14）と同時に、LINE自動予約を使っている患者さんへ、予約の前の日の17時ごろに自動で送る
  - 要らないと言われた患者さんの分は、スタッフが患者さんの画面のチェック1つで外せる・入れ直せる
本物の PostgreSQL を通す。LINE への通信はすべて差し替え、本物には送らない。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.config import Settings
from app.models.audit_log import AuditLog
from app.models.date_override import DateOverride
from app.models.line_user_state import LineUserState
from app.models.notification_log import NotificationLog
from app.models.patient import Patient
from app.models.practitioner_schedule import ScheduleOverride
from app.models.reservation import Reservation
from app.services import line_reminder
from app.utils.datetime_jst import JST
from tests.test_line_change_cancel_real_db import TOKITA, UEDA, _book, _day, _set_state, clinic
from tests.test_line_day_boundary_real_db import _age
from tests.test_line_non_text_events_real_db import _confirming
from tests.test_line_staff_stop_real_db import (
    OPERATOR, STOP, _registered, _rows, _saved_state, deliver, event, press, staff_screen,
)
from tests.test_reservation_line_notice_real_db import _day_label, _set, line_server

TURNED_OFF, TURNED_ON, REMINDED = "LINE_REMINDER_OFF", "LINE_REMINDER_ON", "REMIND_BY_LINE"


def _five_pm(minute: int = 0) -> datetime:
    return datetime.combine(_day(0), time(17, minute), tzinfo=JST)


async def _linked(sessions, **values) -> tuple[str, int]:
    uid = f"U-{uuid4().hex}"
    patient_id = await _registered(sessions, uid)
    if values:
        async with sessions() as db:
            patient = await db.get(Patient, patient_id)
            for key, value in values.items():
                setattr(patient, key, value)
            await db.commit()
    return uid, patient_id


async def _booked(sessions, patient_id, practitioner_id, start="10:00", *, day=1, minutes=60, **values) -> int:
    """前の日までに入っていた予約。"""
    reservation_id = await _book(sessions, patient_id, practitioner_id, _day(day), start, minutes)
    await _set(sessions, reservation_id, **{"created_at": _five_pm() - timedelta(days=1), **values})
    return reservation_id


async def _run(sessions, minute: int = 0) -> None:
    with (
        patch("app.config.settings.line_autopilot_enabled", True),
        patch("app.services.line_reminder.async_session", sessions),
    ):
        await line_reminder.send_due_reminders(now=_five_pm(minute))


async def _reminded(sessions) -> list[AuditLog]:
    return [row for row in await _rows(sessions, AuditLog) if row.action == REMINDED]


# ─── 送る ───


@pytest.mark.asyncio
async def test_the_day_before_the_patient_is_told_the_slot():
    async with clinic() as (sessions, ids), line_server() as server:
        uid, patient_id = await _linked(sessions)
        reservation_id = await _booked(sessions, patient_id, ids["tokita"])
        await _run(sessions)
        (record,) = await _reminded(sessions)

    assert [p["to"] for p in server.pushed] == [uid]
    assert server.delivered == [
        "明日のご予約のお知らせです。\n"
        f"{_day_label(_day(1))} 10:00〜11:00（60分・担当: {TOKITA}）\n"
        "ご来院をお待ちしております。\n"
        "ご都合が変わりましたら、このLINEでお知らせください。"
    ]
    assert record.target_id == reservation_id and record.operator != OPERATOR
    assert uid not in str(record.detail) and "見本" not in str(record.detail), "記録に患者さんの情報が残る"


@pytest.mark.parametrize("channel", ["PHONE", "HOTPEPPER", "WALK_IN", "LINE"])
@pytest.mark.asyncio
async def test_how_the_reservation_was_made_does_not_matter(channel):
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"], channel=channel)
        await _run(sessions)

    assert len(server.delivered) == 1


@pytest.mark.asyncio
async def test_two_reservations_on_the_same_day_are_told_in_one_message():
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["ueda"], "15:00", minutes=30)
        await _booked(sessions, patient_id, ids["tokita"], "10:00")
        await _run(sessions)
        records = await _reminded(sessions)

    (text,) = server.delivered
    lines = text.splitlines()
    assert lines[1].endswith(f"10:00〜11:00（60分・担当: {TOKITA}）") and lines[2].endswith(f"15:00〜15:30（30分・担当: {UEDA}）")
    assert len(records) == 2


@pytest.mark.asyncio
async def test_each_patient_gets_only_their_own_reservation():
    async with clinic() as (sessions, ids), line_server() as server:
        first, first_id = await _linked(sessions)
        second, second_id = await _linked(sessions)
        await _booked(sessions, first_id, ids["tokita"], "10:00")
        await _booked(sessions, second_id, ids["tokita"], "16:00")
        await _run(sessions)

    told = {p["to"]: p["messages"][0]["text"] for p in server.pushed}
    assert set(told) == {first, second}
    assert "10:00" in told[first] and "16:00" not in told[first]
    assert "16:00" in told[second] and "10:00" not in told[second]


# ─── 送らない ───


@pytest.mark.parametrize(
    "values",
    [{"line_reminder_enabled": False}, {"line_autopilot_enabled": False}, {"line_id": None}],
    ids=["外した人", "自動予約が有効でない人", "LINEとつながっていない人"],
)
@pytest.mark.asyncio
async def test_people_who_do_not_get_it(values):
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions, **values)
        await _booked(sessions, patient_id, ids["tokita"])
        await _run(sessions)
        await _run(sessions, 50)
        notices = await _rows(sessions, NotificationLog)

    assert server.pushed == [] and notices == []


@pytest.mark.asyncio
async def test_a_patient_whose_automatic_replies_were_stopped_gets_nothing():
    async with clinic() as (sessions, ids):
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        await press(sessions, patient_id, STOP)
        async with line_server() as server:
            await _run(sessions)

    assert server.pushed == []


@pytest.mark.parametrize("status", ["PENDING", "HOLD", "CHANGE_REQUESTED", "CANCEL_REQUESTED", "CANCELLED", "REJECTED", "EXPIRED"])
@pytest.mark.asyncio
async def test_only_a_settled_reservation_is_told(status):
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"], status=status)
        await _run(sessions)

    assert server.pushed == []


@pytest.mark.parametrize("day", [0, 2])
@pytest.mark.asyncio
async def test_only_tomorrow_is_told(day):
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"], "20:00", day=day)
        await _run(sessions)

    assert server.pushed == []


@pytest.mark.asyncio
async def test_a_reservation_on_a_closed_day_is_not_told():
    """休診日に残っている予約に「ご来院をお待ちしております」と送らない。"""
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        async with sessions() as db:
            db.add(DateOverride(date=_day(1), is_open=False, label="年末年始"))
            await db.commit()
        await _run(sessions)

    assert server.pushed == []


@pytest.mark.asyncio
async def test_a_reservation_on_the_day_off_of_its_practitioner_is_not_told():
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["ueda"], "10:00")
        await _booked(sessions, patient_id, ids["tokita"], "15:00")
        async with sessions() as db:
            db.add(ScheduleOverride(practitioner_id=ids["ueda"], date=_day(1), is_working=False, reason="休み"))
            await db.commit()
        await _run(sessions)

    (text,) = server.delivered
    assert "15:00" in text and "10:00" not in text


@pytest.mark.parametrize("made_at,told", [(time(15, 59), 1), (time(16, 0), 0), (time(17, 20), 0)])
@pytest.mark.asyncio
async def test_a_reservation_made_just_now_is_not_told_again(made_at, told):
    """確定の返事を受け取ったばかりの人に、同じことをもう一度送らない。"""
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(
            sessions, patient_id, ids["tokita"], created_at=datetime.combine(_day(0), made_at, tzinfo=JST)
        )
        await _run(sessions, 30)

    assert len(server.delivered) == told


@pytest.mark.parametrize("switch", ["line_reminder_enabled", "line_autopilot_enabled"])
@pytest.mark.asyncio
async def test_the_switches_stop_every_reminder(switch):
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        with (
            patch("app.config.settings.line_autopilot_enabled", True),
            patch(f"app.config.settings.{switch}", False),
            patch("app.services.line_reminder.async_session", sessions),
        ):
            await line_reminder.send_due_reminders(now=_five_pm(50))
        notices = await _rows(sessions, NotificationLog)

    assert server.pushed == [] and notices == []


def test_reminders_start_together_with_the_opening():
    assert Settings.model_fields["line_reminder_enabled"].default is True


# ─── 1回だけ・やり直し ───


@pytest.mark.asyncio
async def test_it_is_sent_only_once_however_often_the_job_runs():
    async with clinic() as (sessions, ids), line_server(delay=0.05) as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        await asyncio.gather(*(_run(sessions) for _ in range(3)))
        for minute in (10, 20, 50):
            await _run(sessions, minute)
        notices = await _rows(sessions, NotificationLog)

    assert len(server.delivered) == 1 and notices == []


@pytest.mark.asyncio
async def test_a_reservation_moved_to_another_day_is_told_again_the_day_before():
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions)
        reservation_id = await _booked(sessions, patient_id, ids["tokita"])
        await _run(sessions)
        async with sessions() as db:
            reservation = await db.get(Reservation, reservation_id)
            reservation.start_time += timedelta(days=3)
            reservation.end_time += timedelta(days=3)
            await db.commit()
        with (
            patch("app.config.settings.line_autopilot_enabled", True),
            patch("app.services.line_reminder.async_session", sessions),
        ):
            await line_reminder.send_due_reminders(now=_five_pm() + timedelta(days=3))

    assert len(server.delivered) == 2 and _day_label(_day(4)) in server.delivered[1]


@pytest.mark.parametrize("trouble", [500, 429, "timeout_after_accept"])
@pytest.mark.asyncio
async def test_a_failed_send_is_tried_again_and_reaches_the_patient_once(trouble):
    async with clinic() as (sessions, ids), line_server(push=(trouble, 200)) as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        await _run(sessions)
        assert await _reminded(sessions) == [], "送れていないのに送ったと記録した"
        await _run(sessions, 10)
        await _run(sessions, 50)
        notices = await _rows(sessions, NotificationLog)

    assert len(server.delivered) == 1 and notices == []


@pytest.mark.asyncio
async def test_what_could_not_be_sent_to_the_end_is_told_to_the_staff_once():
    async with clinic() as (sessions, ids), line_server(push=(500,)) as server:
        uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        for minute in (0, 10, 40):
            await _run(sessions, minute)
        assert await _rows(sessions, NotificationLog) == [], "まだやり直せるうちに知らせた"
        await _run(sessions, 50)
        (notice,) = await _rows(sessions, NotificationLog)

    assert server.delivered == []
    assert "リマインド" in notice.message and "10:00" in notice.message and TOKITA in notice.message
    assert "見本" not in notice.message.replace(TOKITA, "") and uid not in notice.message


@pytest.mark.asyncio
async def test_a_patient_who_blocked_the_clinic_is_neither_sent_nor_reported():
    async with clinic() as (sessions, ids), line_server(profile=404) as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        await _run(sessions, 50)
        notices = await _rows(sessions, NotificationLog)

    assert server.pushed == [] and notices == []


@pytest.mark.asyncio
async def test_trouble_with_one_patient_does_not_stop_the_others():
    async with clinic() as (sessions, ids), line_server(push=(500, 200)) as server:
        _one, first_id = await _linked(sessions)
        _two, second_id = await _linked(sessions)
        await _booked(sessions, first_id, ids["tokita"], "10:00")
        await _booked(sessions, second_id, ids["tokita"], "16:00")
        await _run(sessions)

    assert len(server.pushed) == 2 and len(server.delivered) == 1


def test_the_job_runs_from_five_to_ten_to_six_in_japan():
    """本番のサーバーの時計は日本時間とは限らないので、時刻の帯を必ず付ける。"""
    from app.services import hold_expiration

    with patch.object(hold_expiration.scheduler, "start"):
        hold_expiration.start_hold_expiration_job()
    try:
        trigger = hold_expiration.scheduler.get_job("line_reminder").trigger
        fired, moment = [], datetime(2027, 1, 7, 0, 0, tzinfo=JST)
        while (moment := trigger.get_next_fire_time(None, moment)).date() == datetime(2027, 1, 7).date():
            fired.append(moment.astimezone(JST).strftime("%H:%M"))
            moment += timedelta(seconds=1)
    finally:
        hold_expiration.scheduler.remove_all_jobs()

    assert fired == ["17:00", "17:10", "17:20", "17:30", "17:40", "17:50"]


# ─── リマインドのあとの返事 ───


async def _after_a_reminder(sessions, ids) -> tuple[str, int]:
    uid, patient_id = await _linked(sessions)
    reservation_id = await _booked(sessions, patient_id, ids["tokita"])
    async with line_server() as server:
        await _run(sessions)
    assert len(server.delivered) == 1
    return uid, reservation_id


_MISREAD = {"intent": "new", "date": None, "time": None}  # 相づちを予約の相談と読んだときの AI の答え


@pytest.mark.parametrize(
    "text",
    [
        "はい", "了解です", "わかりました！", "ありがとうございます😊", "よろしくお願いします", "明日よろしくお願いします",
        "はい、伺います", "明日10時に伺います", "10時に行きます。よろしくお願いします。", "ご連絡ありがとうございます。明日伺います",
        "リマインドありがとうございます", "👍", "OKです", "承知しました。時田先生によろしくお伝えください", "楽しみにしています",
    ],
)
@pytest.mark.asyncio
async def test_a_courtesy_after_the_reminder_starts_nothing(text):
    async with clinic() as (sessions, ids):
        uid, reservation_id = await _after_a_reminder(sessions, ids)
        world = await deliver(sessions, event(uid, "text", text), rollout="autopilot", parse=_MISREAD)
        reservations = await _rows(sessions, Reservation)

    assert world.sent == [], world.text
    assert [(r.id, r.status) for r in reservations] == [(reservation_id, "CONFIRMED")]


@pytest.mark.parametrize(
    "text,parse",
    [
        ("明日行けなくなりました", {"intent": "cancel", "date": _day(1).isoformat()}),
        ("時間を変更したいです", {"intent": "change"}),
        ("11時に伺います", {"intent": "new", "date": _day(1).isoformat(), "time": "11:00"}),
        ("10分遅れます", {"intent": "other", "has_reservation_intent": False}),
        ("はい、来週も予約したいです", {"intent": "new"}),
        ("何時からでしたっけ？", {"intent": "question", "has_reservation_intent": False, "question_category": "reservation_status"}),
    ],
)
@pytest.mark.asyncio
async def test_anything_with_a_request_is_received_as_usual(text, parse):
    async with clinic() as (sessions, ids):
        uid, _reservation_id = await _after_a_reminder(sessions, ids)
        world = await deliver(sessions, event(uid, "text", text), rollout="autopilot", parse=parse)

    assert world.sent, "用件なのに返事をしなかった"


@pytest.mark.asyncio
async def test_a_reminder_in_the_middle_of_a_question_does_not_lose_the_question():
    async with clinic() as (sessions, ids), line_server():
        uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        await _set_state(sessions, uid, "waiting_datetime", {"date": _day(5).isoformat()})
        await _run(sessions)
        mode, context = await _saved_state(sessions, uid)

    assert mode == "waiting_datetime" and context["draft"].get("date") == _day(5).isoformat()


@pytest.mark.parametrize(
    "text, silent", [("はい", True), ("明日よろしくお願いします", True), ("明日行けなくなりました", False)]
)
@pytest.mark.asyncio
async def test_an_old_conversation_is_not_resumed_by_a_reply_to_the_reminder(text, silent):
    """前の日までの途中の会話が残っていても、リマインドへの返事として読む（「改めてご希望の日時を」と返さない）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        await _set_state(sessions, uid, "waiting_datetime", {"date": _day(5).isoformat()})
        await _age(sessions, uid, days=2)
        async with line_server():
            await _run(sessions)
        parse = {"intent": "cancel"} if not silent else _MISREAD
        world = await deliver(sessions, event(uid, "text", text), rollout="autopilot", parse=parse)
        mode, context = await _saved_state(sessions, uid)

    assert (world.sent == []) is silent, world.text
    if silent:
        assert mode == "idle" and not context.get("draft") and world.parsed == 0
    else:
        assert "10:00" in world.text and "キャンセル" in world.text, "取り消す予約の確認に進まなかった"


@pytest.mark.asyncio
async def test_a_yes_to_a_question_still_open_today_is_not_swallowed():
    """予約の確認（はい／いいえ）を待っている途中でリマインドが届いた人の「はい」に、黙らない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _asked = await _confirming(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        async with line_server() as server:
            await _run(sessions)
        world = await deliver(sessions, event(uid, "text", "はい"), rollout="autopilot")

    assert len(server.delivered) == 1
    assert "15:00" in world.text, world.text


@pytest.mark.asyncio
async def test_a_booking_wish_beside_the_stop_is_received_too():
    async with clinic() as (sessions, ids):
        uid, _reservation_id = await _after_a_reminder(sessions, ids)
        world = await deliver(
            sessions, event(uid, "text", "リマインドは要りません。来週の予約も取りたいです"),
            rollout="autopilot", parse={"intent": "new"},
        )
        notices = [row.message for row in await _rows(sessions, NotificationLog)]

    assert world.sent[0]["text"].startswith("かしこまりました。前日のお知らせをお送りしないよう、スタッフに申し伝えます。")
    assert len(world.sent[0]["text"].splitlines()) > 1 and world.parsed >= 1, "予約の話に答えていない"
    assert sum("リマインド" in message for message in notices) == 1


@pytest.mark.asyncio
async def test_a_patient_already_taken_off_the_reminders_is_told_so_without_a_notice():
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _linked(sessions, line_reminder_enabled=False)
        world = await deliver(sessions, event(uid, "text", "リマインドは要りません"), rollout="autopilot")
        notices = await _rows(sessions, NotificationLog)

    assert world.text == "前日のお知らせは、すでにお送りしない設定になっております。"
    assert notices == [] and world.parsed == 0


@pytest.mark.asyncio
async def test_days_later_an_ok_is_read_as_usual():
    """リマインドへの返事として受けるのは、予約の日が終わるまで。"""
    async with clinic() as (sessions, ids):
        uid, reservation_id = await _after_a_reminder(sessions, ids)
        async with sessions() as db:
            from sqlalchemy import select

            state = (await db.execute(select(LineUserState).where(LineUserState.line_user_id == uid))).scalar_one()
            context = dict(state.context_data)
            context[line_reminder.REMINDED_KEY] = {**context[line_reminder.REMINDED_KEY], "day": _day(-1).isoformat()}
            state.context_data = context
            await db.commit()
        world = await deliver(
            sessions, event(uid, "text", "明日10時でお願いします"), rollout="autopilot",
            parse={"intent": "new", "date": _day(1).isoformat(), "time": "10:00"},
        )

    assert world.sent


# ─── 要らないと言われた患者さん（N4） ───


@pytest.mark.parametrize(
    "text",
    ["リマインドは要りません", "リマインドいらないです", "前日のお知らせは止めてください", "リマインドを取り消してください",
     "このお知らせ、もう送らないでください", "リマインド不要です", "前日の連絡はやめてほしい"],
)
@pytest.mark.asyncio
async def test_a_patient_who_does_not_want_it_is_told_to_the_staff(text):
    async with clinic() as (sessions, ids):
        uid, reservation_id = await _after_a_reminder(sessions, ids)
        world = await deliver(sessions, event(uid, "text", text), rollout="autopilot", parse={"intent": "cancel"})
        (notice,) = await _rows(sessions, NotificationLog)
        (reservation,) = await _rows(sessions, Reservation)
        (patient,) = await _rows(sessions, Patient)

    assert "スタッフ" in world.text and "キャンセル" not in world.text and world.parsed == 0, world.text
    assert "リマインド" in notice.message and f"{patient.name}様" in notice.message
    assert reservation.id == reservation_id and reservation.status == "CONFIRMED"
    assert patient.line_reminder_enabled, "外すのはスタッフ"


async def _tick(sessions, patient_id: int, on: bool, logged_in: bool = True):
    async with staff_screen(sessions, logged_in=logged_in) as client:
        return await client.put(f"/api/patients/{patient_id}/line-reminder", json={"enabled": on})


@pytest.mark.asyncio
async def test_the_staff_turn_it_off_and_on_with_one_tick():
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _linked(sessions)
        await _booked(sessions, patient_id, ids["tokita"])
        off = await _tick(sessions, patient_id, False)
        await _run(sessions)
        assert off.status_code == 200 and off.json()["line_reminder_enabled"] is False
        assert server.pushed == []

        on = await _tick(sessions, patient_id, True)
        assert (await _tick(sessions, patient_id, True)).status_code == 200  # 同じ押し直しは記録を増やさない
        await _run(sessions, 10)
        records = [(r.action, r.operator, r.target_id) for r in await _rows(sessions, AuditLog) if r.action != REMINDED]

    assert on.json()["line_reminder_enabled"] is True and len(server.delivered) == 1
    assert records == [(TURNED_OFF, OPERATOR, patient_id), (TURNED_ON, OPERATOR, patient_id)]


@pytest.mark.asyncio
async def test_the_tick_needs_a_login_and_a_known_patient():
    async with clinic() as (sessions, _ids):
        _uid, patient_id = await _linked(sessions)
        refused = await _tick(sessions, patient_id, False, logged_in=False)
        unknown = await _tick(sessions, patient_id + 100, False)
        (patient,) = await _rows(sessions, Patient)

    assert refused.status_code in (401, 403) and unknown.status_code == 404
    assert patient.line_reminder_enabled


@pytest.mark.asyncio
async def test_the_choice_stays_when_the_line_is_unlinked():
    """要らないと言った人が LINE をつなぎ直しても、外したまま。"""
    async with clinic() as (sessions, _ids):
        _uid, patient_id = await _linked(sessions)
        await _tick(sessions, patient_id, False)
        await press(sessions, patient_id, "line-unlink")
        (patient,) = await _rows(sessions, Patient)

    assert patient.line_id is None and patient.line_reminder_enabled is False


@pytest.mark.asyncio
async def test_a_new_patient_gets_reminders_from_the_start():
    async with clinic() as (sessions, _ids):
        await _linked(sessions)
        (patient,) = await _rows(sessions, Patient)

    assert patient.line_reminder_enabled is True
