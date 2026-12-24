"""ホットペッパーの予約メールと LINE自動予約が重なったときに、いま何が起きるかを書き留める（事実の確認）。

動きの正解を決めるテストではない。どう見せるか・どう止めるかはオーナーの決め待ちで、決まったらここを書き換える。
ホットペッパーで取った予約の、LINE からの変更・取消だけは決まった（オーナーの判断 2026-12-23・正解 F14・G6）。
メールの読み取り（文面から日時・氏名を取り出す所）は test_hotpepper_parser.py の担当なので、読み取れた値から始める。
LINE の側は本番と同じ受信箱を通す。
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select, text

from app.api.hotpepper import pending_sync
from app.models.notification_log import NotificationLog
from app.models.patient import Patient
from app.models.reservation import Reservation
from app.services import hotpepper_mail
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import TOKITA, UEDA, _at, _book, _day, _patient, _reservation, clinic
from tests.test_line_robust_real_db import Inbox, _all, _joined

NUMBER = "BE00000001"  # 見本の予約番号


async def _mail(
    sessions, day, hhmm: str, *, event: str = "created", name: str = "記録 太郎", staff=None, number: str = NUMBER
) -> dict:
    """ホットペッパーの予約メールを1通取り込む。"""
    start, minutes = _at(day, hhmm), 60
    parsed = {
        "event_type": event,
        "reservation_number": number,
        "patient_name": name,
        "practitioner_name": staff,
        "practitioner_preference_known": True,
        "start_time": start,
        "end_time": start + timedelta(minutes=minutes),
        "duration_minutes": minutes,
        "menu_name": "見本のメニュー",
    }
    async with sessions() as db:
        with patch("app.services.hotpepper_mail.parse_hotpepper_mail", return_value=parsed):
            return await hotpepper_mail.process_hotpepper_email(db, "見本の本文")


async def _line_booking(sessions, patient_id: int, practitioner_id: int, day, hhmm: str) -> int:
    """LINE自動予約で入った予約（受信の番号がついている）。"""
    reservation_id = await _book(sessions, patient_id, practitioner_id, day, hhmm)
    async with sessions() as db:
        (await db.get(Reservation, reservation_id)).source_ref = f"line:ev-{reservation_id}"
        await db.commit()
    return reservation_id


async def _notices(sessions) -> dict[str, str]:
    async with sessions() as db:
        rows = (await db.execute(select(NotificationLog).order_by(NotificationLog.id))).scalars().all()
    return {row.event_type: row.message for row in rows}


def _seat(reservation: Reservation) -> tuple:
    return reservation.channel, reservation.practitioner_id, reservation.status


@pytest.mark.asyncio
async def test_a_mail_for_the_same_patient_and_time_as_a_line_booking_adds_a_second_reservation():
    """同じ患者さん・同じ時間の LINE の予約があっても、ひも付けず、2件目としてもう1人の担当に入る。
    通知の記録は、重なりの無いふつうの取り込みと同じ「新しい予約」だけ（同じ人の予約が2件になったことは書かれない）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        await _line_booking(sessions, patient_id, ids["ueda"], day, "15:00")
        result = await _mail(sessions, day, "15:00")
        rows = await _all(sessions, patient_id)
        notices = await _notices(sessions)
        await _mail(sessions, _day(10), "15:00", name="見本 花子", number="BE00000002")
        ordinary = await _notices(sessions)

    assert result["status"] == "created"
    assert sorted(_seat(r) for r in rows) == [
        ("HOTPEPPER", ids["tokita"], "CONFIRMED"),
        ("LINE", ids["ueda"], "CONFIRMED"),
    ]
    assert {r.start_time for r in rows} == {_at(day, "15:00")}
    # 取り込んだ予約そのものは「重複候補」に数えない。担当の重なりが無ければ、バッティングの記録は書かない
    assert set(notices) == set(ordinary) == {"new_reservation"}


@pytest.mark.asyncio
async def test_a_mail_for_the_same_patient_and_time_as_a_phone_booking_is_linked_to_it():
    """比べるための事実：受信の番号が無い予約（電話・画面で入れたもの）なら、新しく作らず、その予約にひも付く。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["ueda"], day, "15:00")
        result = await _mail(sessions, day, "15:00")
        rows = await _all(sessions, patient_id)
        notices = await _notices(sessions)

    assert (result["status"], result["reservation_id"]) == ("skipped", own)
    assert [r.source_ref for r in rows] == [NUMBER]
    assert set(notices) == {"hotpepper_linked_existing"}


@pytest.mark.asyncio
async def test_a_mail_naming_the_practitioner_taken_by_a_line_booking_goes_to_the_other_one():
    """別の患者さんが、LINE の予約と同じ担当・同じ時間をホットペッパーで取った。LINE の予約はそのまま。
    ホットペッパーの予約はもう1人の担当に入り、「予約バッティング注意」の記録に、指名どおりでないことが書かれる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _line_booking(sessions, patient_id, ids["tokita"], day, "15:00")
        result = await _mail(sessions, day, "15:00", name="見本 花子", staff=TOKITA)
        kept = await _reservation(sessions, own)
        imported = await _reservation(sessions, result["reservation_id"])
        notices = await _notices(sessions)

    assert (kept.practitioner_id, kept.start_time, kept.status) == (ids["tokita"], _at(day, "15:00"), "CONFIRMED")
    assert _seat(imported) == ("HOTPEPPER", ids["ueda"], "CONFIRMED")
    assert set(notices) == {"hotpepper_conflict", "new_reservation"}
    assert "空きがないため優先順位割当に変更" in notices["hotpepper_conflict"]


@pytest.mark.asyncio
@pytest.mark.parametrize("db_rule", [False, True], ids=["tables_only", "with_the_no_overlap_rule"])
async def test_a_mail_for_a_time_when_everyone_is_booked(db_rule):
    """2人とも埋まっている時間にホットペッパーの予約が届いた。取り込みは、埋まっている担当に重ねて入れようとする。

    - 予約表に「同じ担当の重なりを断る」制約が無いとき：重ねて入り、「予約バッティング注意」に、重なった相手の数（重複候補1件）が書かれる。
    - 制約（最初の移行 001 にある）があるとき：取り込みが例外で止まり、予約も通知の記録も残らない。
    """
    async with clinic() as (sessions, ids):
        day = _day(9)
        if db_rule:
            async with sessions() as db:
                await db.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gist SCHEMA public"))
                await db.execute(text(
                    "ALTER TABLE reservations ADD CONSTRAINT no_overlap EXCLUDE USING gist "
                    "(practitioner_id public.gist_int4_ops WITH =, tstzrange(start_time, end_time) WITH &&) "
                    "WHERE (status IN ('CONFIRMED', 'HOLD', 'PENDING'))"
                ))
                await db.commit()
        _uid, patient_id = await _patient(sessions)
        await _line_booking(sessions, patient_id, ids["tokita"], day, "15:00")
        await _book(sessions, None, ids["ueda"], day, "15:00")
        if db_rule:
            with pytest.raises(Exception, match="no_overlap"):
                await _mail(sessions, day, "15:00", name="見本 花子")
        else:
            await _mail(sessions, day, "15:00", name="見本 花子")
        rows = await _all(sessions)
        notices = await _notices(sessions)

    imported = [_seat(r) for r in rows if r.channel == "HOTPEPPER"]
    if db_rule:
        assert imported == [] and notices == {}
    else:
        assert imported == [("HOTPEPPER", ids["ueda"], "CONFIRMED")]
        assert "重複候補1件" in notices["hotpepper_conflict"]


async def _imported(sessions, day, hhmm: str) -> tuple[str, int, int]:
    """LINE の本人に、ホットペッパーで入った予約が1件だけある状態にする。"""
    uid, patient_id = await _patient(sessions)
    await _setup(sessions)
    result = await _mail(sessions, day, hhmm, staff=UEDA)
    assert (await _reservation(sessions, result["reservation_id"])).patient_id == patient_id
    return uid, patient_id, result["reservation_id"]


async def _handed_to_the_rpa(sessions) -> list[int]:
    async with sessions() as db:
        return [item["id"] for item in await pending_sync(db=db)]


@pytest.mark.asyncio
async def test_a_hotpepper_booking_is_not_cancelled_from_line():
    """ホットペッパーで入った予約は、LINE からは取り消さず、ホットペッパーか電話を案内する（正解 F14・G6）。"""
    async with clinic() as (sessions, _ids):
        day = _day(9)
        uid, _patient_id, booked = await _imported(sessions, day, "15:00")
        box = Inbox(sessions)
        said = _joined(await box.say(uid, "予約をキャンセルしたいです", {"intent": "cancel"}))
        after = await _reservation(sessions, booked)
        notices = await _notices(sessions)
        handed = await _handed_to_the_rpa(sessions)

    assert (after.status, after.source_ref) == ("CONFIRMED", NUMBER)
    assert f"{day.month}/{day.day}(" in said and "15:00" in said and "ホットペッパーかお電話で" in said, said
    assert "reservation_cancelled" not in notices
    assert handed == []


@pytest.mark.asyncio
async def test_a_hotpepper_booking_is_not_moved_from_line_and_still_follows_its_mails():
    """LINE からの変更では動かさない（正解 F14）。そのあとも、ホットペッパーの変更・取消のメールどおりに動く。"""
    async with clinic() as (sessions, _ids):
        day = _day(9)
        uid, _patient_id, booked = await _imported(sessions, day, "15:00")
        box = Inbox(sessions)
        said = _joined(await box.say(uid, "予約を17時に変更したいです", {"intent": "change", "time": "17:00"}))
        kept = await _reservation(sessions, booked)
        await _mail(sessions, day, "16:00", event="changed", staff=UEDA)
        moved = await _reservation(sessions, booked)
        result = await _mail(sessions, day, "16:00", event="cancelled")
        cancelled = await _reservation(sessions, booked)

    assert (kept.start_time, kept.channel, kept.source_ref) == (_at(day, "15:00"), "HOTPEPPER", NUMBER)
    assert "ホットペッパーかお電話で" in said, said
    assert moved.start_time == _at(day, "16:00")
    assert (result["status"], cancelled.status) == ("cancelled", "CANCELLED")


@pytest.mark.asyncio
async def test_a_mail_with_another_spelling_of_the_name_makes_another_patient():
    """氏名の書き方が違うと、同じ人とは見なさず、別の患者さんとして入る（LINE の本人の予約一覧には出ない）。"""
    async with clinic() as (sessions, _ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        result = await _mail(sessions, day, "15:00", name="見本 次郎")
        imported = await _reservation(sessions, result["reservation_id"])
        async with sessions() as db:
            owner = await db.get(Patient, imported.patient_id)

    assert imported.patient_id != patient_id
    assert owner.line_id is None
