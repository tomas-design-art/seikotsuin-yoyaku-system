"""スタッフが担当を振り替えた・変更を承認した予約を、LINE が「さっき取った予約」「前回の予約」と取り違えない。

どちらの操作も「前の予約を取消・新しい予約を確定」にする。患者さんから見れば前からある予約が動いただけなので、
予約表でドラッグして同じ所へ動かしたとき（予約を取った日は変わらない）と、LINE の返事が同じになる。

LINE が予約を取った日の新しい順で見るのは2か所：
  - 済んだ確認の［はい］の押し直しに伝える、済んだ旨と今の予約の日時（正解 Q35）
  - 「前回の内容」で進む・「前回と同じ施術時間」と聞くときの、前回の予約（正解 C6・C8）
本物の PostgreSQL と、本番と同じ受信箱を通す。
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update

from app.models.menu import Menu
from app.models.reservation import Reservation
from app.utils.datetime_jst import now_jst
from tests.test_line_after_staff_replaced_booking_real_db import _replace
from tests.test_line_change_cancel_real_db import _at, _book, _day, _patient, _state, clinic
from tests.test_line_robust_real_db import Inbox, _all, _ask_change, _ask_new, _confirmed, _data, _joined, _setup, _stamp
from tests.test_reservation_line_notice_real_db import _call, _set

BY_STAFF = ["transfer", "approve", "transfer_by_drag", "approve_by_drag"]  # *_by_drag は見本（番号も取った日も変わらない）


async def _booked_before(sessions, patient_id: int, staff: int, day, days_ago: int, **values) -> int:
    """何日か前に LINE で取った 13:00 の予約。"""
    own = await _book(sessions, patient_id, staff, day, "13:00")
    await _set(sessions, own, source_ref=f"line:mihon-{own}", created_at=now_jst() - timedelta(days=days_ago), **values)
    return own


def _moved_to(how: str) -> str:
    return "18:00" if how.startswith("approve") else "13:00"


# ─── 済んだ確認の［はい］の押し直し（Q35） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("days_ago", [10, 0])
@pytest.mark.parametrize("how", BY_STAFF)
async def test_yes_pressed_again_tells_the_booking_just_made(how, days_ago):
    """いま LINE で取った予約の日時を伝える。前からある予約（10日前・同じ日の少し前）が動いていても、そちらを言わない。"""
    async with clinic() as (sessions, ids):
        day, other = _day(9), _day(12)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        before = await _booked_before(sessions, patient_id, ids["tokita"], other, days_ago)
        box = Inbox(sessions)
        yes = _data(await _ask_new(box, uid, day), "はい")
        await box.tap(uid, yes)
        await _replace(sessions, ids, how, before, other, "13:00", "18:00")
        text = _joined(await box.tap(uid, yes))

    assert f"{_stamp(day, '15:00')}のご予約は確定済み" in text, text
    assert f"{_stamp(other, _moved_to(how))}のご予約は確定済み" not in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("how", BY_STAFF)
async def test_a_late_yes_does_not_call_an_old_booking_just_booked(how):
    """［いいえ］で終えた確認に、あとから［はい］：予約は取れていない。10日前の予約が動いただけのものを「確定済み」と言わない。"""
    async with clinic() as (sessions, ids):
        day, other = _day(9), _day(12)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        before = await _booked_before(sessions, patient_id, ids["tokita"], other, 10)
        box = Inbox(sessions)
        asked = await _ask_new(box, uid, day)
        await box.tap(uid, _data(asked, "いいえ"))
        await _replace(sessions, ids, how, before, other, "13:00", "18:00")
        text = _joined(await box.tap(uid, _data(asked, "はい")))

    assert text and "確定済み" not in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("how", BY_STAFF)
async def test_the_booking_just_made_is_still_told_after_staff_moved_it(how):
    """いま LINE で取った予約そのものをスタッフが動かした：押し直しには、済んだ旨と動いたあとの日時を伝える（今の予約の日時）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        yes = _data(await _ask_new(box, uid, day), "はい")
        await box.tap(uid, yes)
        (made,) = await _all(sessions, patient_id)
        await _replace(sessions, ids, how, made.id, day, "15:00", "18:00")
        text = _joined(await box.tap(uid, yes))

    now = "18:00" if how.startswith("approve") else "15:00"
    assert f"{_stamp(day, now)}のご予約は確定済み" in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["はい", "いいえ"])
@pytest.mark.parametrize("how", BY_STAFF)
async def test_the_change_just_made_is_still_told_after_staff_moved_it(how, answer):
    """LINE で変更した予約をスタッフが動かした：変更の確認の押し直しにも、変更済みの旨と今の予約の日時を伝える。何も動かさない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _booked_before(sessions, patient_id, ids["tokita"], day, 10)
        box = Inbox(sessions)
        asked = await _ask_change(box, uid, own, day, "16:00")
        await box.tap(uid, _data(asked, "はい"))
        await _replace(sessions, ids, how, own, day, "16:00", "18:00")
        text = _joined(await box.tap(uid, _data(asked, answer)))
        booked = await _confirmed(sessions, patient_id)

    now = "18:00" if how.startswith("approve") else "16:00"
    assert f"{_stamp(day, now)}のご予約は変更済み" in text, text
    assert booked == [f"{day:%m-%d} {now}"]


# ─── 前回の予約（C6・C8） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("how", BY_STAFF)
async def test_the_previous_booking_is_the_one_booked_last(how):
    """前回の内容で進むときの「前回」は、最後に取った予約。その前に取った予約が動いても、そちらのメニュー・分数にしない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        async with sessions() as db:
            older = Menu(name="見本ケア", duration_minutes=30, is_active=True, display_order=1)
            last = Menu(name="見本マッスル", duration_minutes=60, is_active=True, display_order=2)
            db.add_all([older, last])
            await db.commit()
            menus = {"older": older.id, "last": last.id}
        before = await _booked_before(sessions, patient_id, ids["tokita"], _day(12), 10, menu_id=menus["older"])
        await _booked_before(sessions, patient_id, ids["tokita"], _day(-14), 5, menu_id=menus["last"])
        await _replace(sessions, ids, how, before, _day(12), "13:00", "18:00")
        box = Inbox(sessions)
        told = await box.say(
            uid, f"{day.month}/{day.day}の15時から予約したいです",
            {"intent": "new", "date": day.isoformat(), "time": "15:00"},
        )
        draft = (await _state(sessions, uid))["draft"]

    assert draft.get("menu_name") == "見本マッスル", (draft, _joined(told))
    assert draft.get("duration_minutes") == 60, draft


@pytest.mark.asyncio
@pytest.mark.parametrize("hold", ["HOLD", "EXPIRED"])
async def test_a_slot_only_asked_for_is_not_the_previous_booking(hold):
    """変更の申請で押さえただけの枠（承認の前・期限切れ）は、取った予約ではない。前回は、最後に取った予約のまま。"""
    async with clinic() as (sessions, ids):
        day, other = _day(9), _day(12)
        uid, patient_id = await _patient(sessions)
        async with sessions() as db:
            older = Menu(name="見本ケア", duration_minutes=30, is_active=True, display_order=1)
            last = Menu(name="見本マッスル", duration_minutes=60, is_active=True, display_order=2)
            db.add_all([older, last])
            await db.commit()
            menus = {"older": older.id, "last": last.id}
        before = await _booked_before(sessions, patient_id, ids["tokita"], other, 10, menu_id=menus["older"])
        await _booked_before(sessions, patient_id, ids["tokita"], _day(-14), 5, menu_id=menus["last"])
        asked = await _call(sessions, "POST", f"/api/reservations/{before}/change-request", {
            "new_start_time": _at(other, "18:00").isoformat(), "new_end_time": _at(other, "18:30").isoformat(),
        })
        assert asked.status_code == 200, asked.text
        async with sessions() as db:
            await db.execute(update(Reservation).where(Reservation.status == "HOLD").values(status=hold))
            await db.commit()
        box = Inbox(sessions)
        told = await box.say(
            uid, f"{day.month}/{day.day}の15時から予約したいです",
            {"intent": "new", "date": day.isoformat(), "time": "15:00"},
        )
        draft = (await _state(sessions, uid))["draft"]

    assert (draft.get("menu_name"), draft.get("duration_minutes")) == ("見本マッスル", 60), (draft, _joined(told))
