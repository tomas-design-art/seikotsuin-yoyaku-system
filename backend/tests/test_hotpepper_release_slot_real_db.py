"""ホットペッパーの枠を空ける知らせ（N1・CD68）。本物の PostgreSQL と実際の LINE の処理で固定する。

オーナーの判断 2026-12-23（docs/line-autopilot/01_正解の一覧.md の N1・F4、03 の CD68）：
  - LINE で取り消された予約が、ホットペッパー側に押さえ済みだったときだけ「枠を空ける」知らせを1件出す
  - まだ押さえていなければ出さない。ホットペッパーから来た予約・スタッフの取消でも出さない
  - LINE の変更で元の枠が空いたときは、知らせを増やさず、今ある「予約の変更」の文に元の枠を空ける旨を1行足す
Claude Code が決めたこと 2026-12-23（CD81）：
  - RPA が枠を押さえている最中に LINE で取り消され、あとから「押さえた」の報告が来たときも、枠を空ける知らせを1件だけ出す
Claude Code が決めたこと 2026-12-24（根拠は N1・F4＝古い枠を空けるのは手作業）：
  - RPA が枠を押さえている最中に LINE で動かされ、あとから「押さえた」の報告が来たときも、動かす前の枠を空ける知らせを
    1件だけ出す。スタッフが動かしたときは出さない
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.api.hotpepper import MarkSyncedRequest, mark_synced
from app.models.notification_log import NotificationLog
from app.models.reservation import Reservation
from app.services import hotpepper_slot_notice, reservation_service
from app.services.hotpepper_booking_guard import HotpepperBookingError
from app.utils.datetime_jst import JST
from tests.test_booking_number_follows_real_db import _change_and_approve
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import TOKITA, UEDA, YES, _at, _book, _day, _patient, _reservation, clinic
from tests.test_line_robust_real_db import Inbox, _ask_both, _ask_cancel, _ask_change, _data
from tests.test_line_staff_stop_real_db import staff_screen
from tests.test_reservation_line_notice_real_db import staff_moves
from tests.test_same_slot_at_once_real_db import _another_patient, _transfer

RELEASE = "hotpepper_release_slot"
FREE_THE_SLOT = "ホットペッパーの枠を空けてください"


async def _held(sessions, reservation_id: int, *, by: str = "rpa", **values) -> None:
    """ホットペッパー側に押さえ済みにする（by＝rpa か human）。"""
    async with sessions() as db:
        reservation = await db.get(Reservation, reservation_id)
        reservation.hotpepper_synced = True
        reservation.synced_by = by
        for key, value in values.items():
            setattr(reservation, key, value)
        await db.commit()


async def _told(sessions, event_type: str) -> list[tuple[int, str]]:
    async with sessions() as db:
        rows = await db.execute(
            select(NotificationLog).where(NotificationLog.event_type == event_type).order_by(NotificationLog.id)
        )
        return [(row.reservation_id, row.message) for row in rows.scalars().all()]


def _slot(day, start: str, end: str, practitioner: str = TOKITA) -> str:
    return f"{day.month}/{day.day}({'月火水木金土日'[day.weekday()]}) {start}-{end} {practitioner}"


# ─── LINE の取消 ───


@pytest.mark.parametrize("by", ["rpa", "human"])
@pytest.mark.asyncio
async def test_cancelling_a_held_reservation_by_line_asks_the_staff_to_free_the_slot(by):
    """日付・曜日・時刻・担当と「ホットペッパーの枠を空けてください」を1件。患者さんへの返事には書かない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _held(sessions, own, by=by)
        box = Inbox(sessions)
        await box.tap(uid, _data(await _ask_cancel(box, uid), "はい"))
        status = (await _reservation(sessions, own)).status
        told = await _told(sessions, RELEASE)

    assert status == "CANCELLED"
    assert told == [(own, f"{_slot(day, '13:00', '14:00')}\n{FREE_THE_SLOT}")]
    assert "ホットペッパー" not in box.text(uid)


@pytest.mark.asyncio
async def test_there_is_no_notice_when_no_slot_was_held_for_us():
    """まだ押さえていない予約では出さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        box = Inbox(sessions)
        await box.tap(uid, _data(await _ask_cancel(box, uid), "はい"))
        told = await _told(sessions, RELEASE)

    assert told == []


@pytest.mark.parametrize("intent, said", [("cancel", "予約をキャンセルしたいです"), ("change", "予約を16時に変更したいです")])
@pytest.mark.asyncio
async def test_a_booking_from_hotpepper_stays_and_makes_no_notice(intent, said):
    """ホットペッパーから来た予約（あちらの予約そのもの）は、LINE では動かさず・消さない（F14・G6）。知らせも出ない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _held(sessions, own, channel="HOTPEPPER")
        box = Inbox(sessions)
        await box.say(uid, said, {"intent": intent, **({"time": "16:00"} if intent == "change" else {})})
        kept = await _reservation(sessions, own)
        told = [await _told(sessions, kind) for kind in (RELEASE, "reservation_changed", "reservation_cancelled")]

    assert (kept.status, kept.start_time, kept.hotpepper_synced) == ("CONFIRMED", _at(day, "13:00"), True)
    assert told == [[], [], []]


@pytest.mark.asyncio
async def test_a_second_yes_and_a_redelivered_yes_do_not_ask_twice():
    """［はい］が2回届く・同じ受信が送り直される・取消のあとの返事が送れずやり直す：知らせは1件のまま。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        await _held(sessions, own)
        box = Inbox(sessions)
        yes = _data(await _ask_cancel(box, uid), "はい")
        box.status = lambda kind, to: 500  # 取消は済んだが、返事が送れない
        first = box.event(uid, data=yes)
        await box.receive(first)
        await box.work(rounds=3)
        box.status = lambda kind, to: 200
        await box.receive(first)
        await box.work(rounds=2)
        await box.tap(uid, yes)
        status = (await _reservation(sessions, own)).status
        told = await _told(sessions, RELEASE)

    assert status == "CANCELLED"
    assert [reservation_id for reservation_id, _message in told] == [own]


@pytest.mark.asyncio
async def test_cancelling_both_asks_once_for_each_reservation():
    """「両方」は1回の確認で2件とも取り消す（オーナーの判断 Q04・CD62）。知らせは予約ごとに1件。"""
    async with clinic() as (sessions, ids):
        day, other = sorted((_day(9), _day(12)))
        uid, patient_id = await _patient(sessions)
        first = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        rest = await _book(sessions, patient_id, ids["ueda"], other, "15:00", minutes=30)
        await _held(sessions, first)
        await _held(sessions, rest)
        box = Inbox(sessions)
        await box.tap(uid, _data(await _ask_both(box, uid), "はい"))
        told = await _told(sessions, RELEASE)

    assert told == [
        (first, f"{_slot(day, '13:00', '14:00')}\n{FREE_THE_SLOT}"),
        (rest, f"{_slot(other, '15:00', '15:30', UEDA)}\n{FREE_THE_SLOT}"),
    ]


@pytest.mark.asyncio
async def test_a_reservation_moved_after_it_was_held_is_not_held_any_more():
    """押さえたあとで動かした予約は、新しい枠をまだ押さえていない。取り消しても「枠を空ける」とは言わない（F4・CD68）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _held(sessions, own)
        async with sessions() as db:
            await reservation_service.reschedule_reservation(db, own, _at(day, "16:00"), _at(day, "17:00"))
        box = Inbox(sessions)
        await box.tap(uid, _data(await _ask_cancel(box, uid), "はい"))
        told = await _told(sessions, RELEASE)

    assert told == []


@pytest.mark.asyncio
async def test_a_cancel_by_the_staff_does_not_make_this_notice():
    """スタッフが画面で取り消した（自分で枠を空けられる）ときは出さない。N1 は LINE で取り消されたときだけ。"""
    async with clinic() as (sessions, ids):
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        await _held(sessions, own)
        async with sessions() as db:
            await reservation_service.transition_status(db, own, "CANCELLED")
            await db.commit()
        by_service = await _told(sessions, RELEASE)
        asked = await _book(sessions, patient_id, ids["tokita"], _day(12), "13:00")
        await _held(sessions, asked, status="CANCEL_REQUESTED")
        async with staff_screen(sessions) as client:
            approved = await client.post(f"/api/reservations/{asked}/cancel-approve")
        status = (await _reservation(sessions, asked)).status
        by_screen = await _told(sessions, RELEASE)

    assert by_service == []
    assert approved.status_code == 200 and status == "CANCELLED", approved.text
    assert by_screen == []


# ─── 取り消されたあとに届く「押さえた」の報告（CD81） ───


async def _report(sessions, key: int | str, by: str = "rpa") -> dict:
    """RPA（または人）の「押さえた」の報告。"""
    async with sessions() as db:
        return await mark_synced(str(key), MarkSyncedRequest(synced_by=by), db)


async def _cancel_by_line(sessions, uid: str) -> Inbox:
    box = Inbox(sessions)
    await box.tap(uid, _data(await _ask_cancel(box, uid), "はい"))
    return box


async def _cancelled_before_the_hold(sessions, ids, day) -> int:
    """RPA が押さえている最中（まだ報告が無い）に、LINE で取り消された予約。"""
    uid, patient_id = await _patient(sessions)
    own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
    await _cancel_by_line(sessions, uid)
    assert (await _reservation(sessions, own)).status == "CANCELLED"
    assert await _told(sessions, RELEASE) == []
    return own


@pytest.mark.asyncio
async def test_a_hold_reported_after_the_line_cancel_asks_the_staff_once():
    """報告の返事は今のまま。同じ報告がくり返し・同時に来ても、知らせは1件。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        own = await _cancelled_before_the_hold(sessions, ids, day)
        answers = list(await asyncio.gather(_report(sessions, own), _report(sessions, own)))
        answers += [await _report(sessions, own), await _report(sessions, own, by="human")]
        after = await _reservation(sessions, own)
        told = await _told(sessions, RELEASE)

    assert answers == [{"status": "ok", "reservation_id": own}] * 4
    assert told == [(own, f"{_slot(day, '13:00', '14:00')}\n{FREE_THE_SLOT}")]
    assert (after.status, after.hotpepper_synced, after.synced_by) == ("CANCELLED", True, "rpa")


@pytest.mark.asyncio
async def test_the_notice_does_not_depend_on_notices_the_staff_already_finished():
    """スタッフが「完了」で消した知らせは残らない。取消の知らせを先に消していても出し、空ける知らせを消したあとの再報告では出さない。"""
    async with clinic() as (sessions, ids):
        own = await _cancelled_before_the_hold(sessions, ids, _day(9))
        async with staff_screen(sessions) as client:
            assert (await client.delete("/api/notifications/")).status_code == 200
            await _report(sessions, own)
            told = await _told(sessions, RELEASE)
            assert (await client.delete("/api/notifications/")).status_code == 200
        await _report(sessions, own)
        again = await _told(sessions, RELEASE)

    assert [reservation_id for reservation_id, _message in told] == [own]
    assert again == []


@pytest.mark.asyncio
async def test_a_hold_reported_while_the_reply_is_being_sent_is_not_missed():
    """取り消したあと、患者さんへの返事を送り終わる前に報告が来ても出す。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        box = Inbox(sessions)
        yes = _data(await _ask_cancel(box, uid), "はい")
        send, seen = box._post, []

        async def report_then_send(client, url, **kwargs):
            if not seen:
                seen.append((await _reservation(sessions, own)).status)
                await _report(sessions, own)
            return await send(client, url, **kwargs)

        box._post = report_then_send
        await box.tap(uid, yes)
        told = await _told(sessions, RELEASE)

    assert seen == ["CANCELLED"]
    assert [reservation_id for reservation_id, _message in told] == [own]


@pytest.mark.parametrize("first", ["report", "cancel"])
@pytest.mark.asyncio
async def test_a_report_and_a_line_cancel_at_the_same_time_make_exactly_one_notice(first):
    """報告と LINE の取消が同時でも、あとの方が先の方の結果を見て、1件だけ出す。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        box = Inbox(sessions)
        yes = _data(await _ask_cancel(box, uid), "はい")
        async with sessions() as db:
            # 先の方は、書いたあと確定する直前で止まっている
            if first == "report":
                reservation = await db.get(Reservation, own)
                reservation.hotpepper_synced, reservation.synced_by = True, "rpa"
                await db.flush()
                later = asyncio.create_task(box.tap(uid, yes))
            else:
                slot = await hotpepper_slot_notice.held_slot(db, own)
                await reservation_service.transition_status(db, own, "CANCELLED")
                await hotpepper_slot_notice.notify_slot_to_free(db, own, slot)
                later = asyncio.create_task(_report(sessions, own))
            await asyncio.sleep(0.7)
            await db.commit()
        await asyncio.wait_for(later, 20)
        after = await _reservation(sessions, own)
        told = await _told(sessions, RELEASE)

    assert (after.status, after.hotpepper_synced) == ("CANCELLED", True)
    assert [reservation_id for reservation_id, _message in told] == [own]


@pytest.mark.asyncio
async def test_a_repeated_report_for_a_slot_already_told_at_the_cancel_does_not_ask_again():
    """押さえ済みのうちに取り消されて、もう知らせてある予約：遅れて届いた報告で2件目を出さない（人が先に「押さえ済み」にした場合も）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        await _held(sessions, own, by="human")
        await _cancel_by_line(sessions, uid)
        before = await _told(sessions, RELEASE)
        await _report(sessions, own)
        await _report(sessions, own)
        told = await _told(sessions, RELEASE)

    assert [reservation_id for reservation_id, _message in before] == [own]
    assert told == before


@pytest.mark.asyncio
async def test_a_retried_cancel_does_not_open_the_way_for_a_second_notice():
    """取消は済んだが返事が送れず、取消の処理がやり直された予約：遅れて届いた RPA の報告で2件目を出さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        await _held(sessions, own, by="human")
        box = Inbox(sessions)
        yes = _data(await _ask_cancel(box, uid), "はい")
        box.status = lambda kind, to: 500
        await box.receive(box.event(uid, data=yes))
        await box.work(rounds=3)
        await _report(sessions, own)
        told = await _told(sessions, RELEASE)

    assert [reservation_id for reservation_id, _message in told] == [own]


@pytest.mark.parametrize("case", ["staff_screen", "staff_service", "not_cancelled", "came_from_hotpepper"])
@pytest.mark.asyncio
async def test_a_report_makes_no_notice_unless_the_patient_cancelled_by_line(case):
    """スタッフの取消・取り消されていない予約・ホットペッパーから来た予約では、今までどおり知らせない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        if case == "staff_screen":
            async with staff_screen(sessions) as client:
                approved = await client.post(f"/api/reservations/{own}/cancel-approve")
            assert approved.status_code == 200, approved.text
        elif case == "staff_service":
            async with sessions() as db:
                await reservation_service.transition_status(db, own, "CANCELLED")
                await db.commit()
        elif case == "came_from_hotpepper":
            async with sessions() as db:
                (await db.get(Reservation, own)).channel = "HOTPEPPER"
                await db.commit()
            # LINE からは取り消せず、案内だけになる（正解 F14）
            box = Inbox(sessions)
            await box.say(uid, "予約をキャンセルしたいです", {"intent": "cancel"})
            assert "ホットペッパー" in box.text(uid)
            assert (await _reservation(sessions, own)).status == "CONFIRMED"
        answer = await _report(sessions, own)
        told = await _told(sessions, RELEASE)

    assert answer == {"status": "ok", "reservation_id": own}
    assert told == []


@pytest.mark.asyncio
async def test_a_person_marking_the_cancelled_reservation_does_not_ask_but_the_rpa_report_after_it_does():
    """CD81 は RPA の報告のとき。人の「押さえ済み」は今までどおりで、そのあと RPA の報告が来たら出す。"""
    async with clinic() as (sessions, ids):
        own = await _cancelled_before_the_hold(sessions, ids, _day(9))
        await _report(sessions, own, by="human")
        by_person = await _told(sessions, RELEASE)
        await _report(sessions, own)
        by_rpa = await _told(sessions, RELEASE)

    assert by_person == []
    assert [reservation_id for reservation_id, _message in by_rpa] == [own]


@pytest.mark.asyncio
async def test_a_report_of_an_older_round_is_still_answered_as_stale():
    """押さえている最中に動かされ、そのあと LINE で取り消された予約：古い回の報告の返事は今のまま（stale）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        async with sessions() as db:
            await reservation_service.reschedule_reservation(db, own, _at(day, "16:00"), _at(day, "17:00"))
        await _cancel_by_line(sessions, uid)
        stale = await _report(sessions, own)
        after_stale = await _told(sessions, RELEASE)
        current = await _report(sessions, f"{own}-2")
        told = await _told(sessions, RELEASE)

    assert stale == {"status": "stale", "reservation_id": own, "current_key": f"{own}-2"}
    assert after_stale == []
    assert current["status"] == "ok"
    assert told == [(own, f"{_slot(day, '16:00', '17:00')}\n{FREE_THE_SLOT}")]


# ─── LINE の変更：「予約の変更」の文に1行足す ───


async def _change_by_line(sessions, uid: str, reservation_id: int, day, hhmm: str) -> str:
    box = Inbox(sessions)
    await box.tap(uid, _data(await _ask_change(box, uid, reservation_id, day, hhmm), "はい"))
    return box.text(uid)


@pytest.mark.asyncio
async def test_moving_a_held_reservation_by_line_adds_one_line_about_the_old_slot():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _held(sessions, own)
        said = await _change_by_line(sessions, uid, own, day, "16:00")
        moved = await _reservation(sessions, own)
        changed = await _told(sessions, "reservation_changed")
        released = await _told(sessions, RELEASE)

    assert moved.start_time == _at(day, "16:00")
    assert len(changed) == 1 and changed[0][0] == own
    first_line, *added = changed[0][1].split("\n")
    assert first_line == f"予約変更: 予約#{own} → {day:%m/%d} 16:00-17:00"
    assert added == [f"元の枠 {_slot(day, '13:00', '14:00')}：{FREE_THE_SLOT}"]
    assert released == [], "知らせの種類・件数を増やさない"
    assert "ホットペッパー" not in said
    assert (moved.hotpepper_synced, moved.hotpepper_sync_round) == (False, 2), "新しい枠は押さえ直す（F4）"


@pytest.mark.asyncio
async def test_the_change_notice_stays_as_it_is_when_no_slot_was_held_for_us():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _change_by_line(sessions, uid, own, day, "16:00")
        changed = await _told(sessions, "reservation_changed")

    assert changed == [(own, f"予約変更: 予約#{own} → {day:%m/%d} 16:00-17:00")]


@pytest.mark.asyncio
async def test_a_move_by_the_staff_does_not_add_the_line():
    """スタッフが予約表で動かしたときの文は今のまま（CD68 は LINE の変更で動いたとき）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _held(sessions, own)
        async with sessions() as db:
            await reservation_service.reschedule_reservation(db, own, _at(day, "16:00"), _at(day, "17:00"))
        changed = await _told(sessions, "reservation_changed")

    assert changed == [(own, f"予約変更: 予約#{own} → {day:%m/%d} 16:00-17:00")]


@pytest.mark.asyncio
async def test_a_change_of_only_the_length_keeps_the_held_slot():
    """始まりも担当も同じで分数だけ変わったとき：押さえた枠はその予約のもの。「空けてください」とは言わない（Claude Code が決めたこと）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _held(sessions, own)
        async with sessions() as db:
            await reservation_service.reschedule_reservation(
                db, own, _at(day, "13:00"), _at(day, "13:30"), ids["tokita"], changed_by_line=True
            )
        after = await _reservation(sessions, own)
        changed = await _told(sessions, "reservation_changed")

    assert after.end_time.astimezone(JST) == _at(day, "13:30") and after.hotpepper_synced is True
    assert changed == [(own, f"予約変更: 予約#{own} → {day:%m/%d} 13:00-13:30")]


@pytest.mark.asyncio
async def test_a_change_of_only_the_practitioner_frees_the_old_practitioner():
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _held(sessions, own)
        async with sessions() as db:
            await reservation_service.reschedule_reservation(
                db, own, _at(day, "13:00"), _at(day, "14:00"), ids["ueda"], changed_by_line=True
            )
        changed = await _told(sessions, "reservation_changed")

    assert changed[0][1].split("\n")[1:] == [f"元の枠 {_slot(day, '13:00', '14:00', TOKITA)}：{FREE_THE_SLOT}"]


# ─── LINE で動かしたあとに届く「押さえた」の報告 ───


async def _move(sessions, reservation_id: int, day, start: str, practitioner_id=None, *, by_line: bool, minutes=60) -> None:
    """予約を動かす。by_line＝LINE の変更と同じ呼び方、そうでなければスタッフの予約表と同じ呼び方。"""
    begin = _at(day, start)
    async with sessions() as db:
        await reservation_service.reschedule_reservation(
            db, reservation_id, begin, begin + timedelta(minutes=minutes), practitioner_id, changed_by_line=by_line
        )


def _stale(reservation_id: int, current_round: int) -> dict:
    return {"status": "stale", "reservation_id": reservation_id, "current_key": f"{reservation_id}-{current_round}"}


def _free(day, start: str, end: str, practitioner: str = TOKITA) -> str:
    return f"{_slot(day, start, end, practitioner)}\n{FREE_THE_SLOT}"


@pytest.mark.asyncio
async def test_a_hold_reported_after_the_line_change_asks_the_staff_once_to_free_the_old_slot():
    """空けるのは動かす前の枠。報告の返事と、新しい枠を押さえ直す流れは今のまま。同じ報告が同時に・くり返し来ても1件。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        said = await _change_by_line(sessions, uid, own, day, "16:00")
        before = await _told(sessions, RELEASE)
        answers = list(await asyncio.gather(*(_report(sessions, own) for _ in range(3))))
        answers.append(await _report(sessions, own))
        after = await _reservation(sessions, own)
        told = await _told(sessions, RELEASE)
        changed = await _told(sessions, "reservation_changed")
        current = await _report(sessions, f"{own}-2")
        at_last = await _told(sessions, RELEASE)

    assert before == []
    assert answers == [_stale(own, 2)] * 4
    assert told == [(own, _free(day, "13:00", "14:00"))]
    assert changed == [(own, f"予約変更: 予約#{own} → {day:%m/%d} 16:00-17:00")]
    assert (after.start_time, after.hotpepper_synced, after.synced_by) == (_at(day, "16:00"), False, None)
    assert current == {"status": "ok", "reservation_id": own} and at_last == told
    assert "ホットペッパー" not in said


@pytest.mark.asyncio
async def test_the_old_slot_is_not_asked_again_after_the_staff_finished_the_notice():
    """［完了］で消した知らせは残らない。消したあとに同じ報告がもう一度来ても出さない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _move(sessions, own, day, "16:00", by_line=True)
        await _report(sessions, own)
        told = await _told(sessions, RELEASE)
        async with staff_screen(sessions) as client:
            assert (await client.delete("/api/notifications/")).status_code == 200
        await _report(sessions, own)
        again = await _told(sessions, RELEASE)

    assert told == [(own, _free(day, "13:00", "14:00"))]
    assert again == []


@pytest.mark.parametrize("reported", [(1,), (2,), (1, 2), (2, 1)])
@pytest.mark.asyncio
async def test_after_two_line_changes_each_report_names_the_slot_it_held(reported):
    """2回動かした（担当も変わった）：報告が来た回の枠だけを、その回の日時・担当で知らせる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _move(sessions, own, day, "16:00", ids["ueda"], by_line=True, minutes=30)
        await _move(sessions, own, day, "18:00", by_line=True, minutes=30)
        answers = [await _report(sessions, own if number == 1 else f"{own}-{number}") for number in reported * 2]
        told = await _told(sessions, RELEASE)

    slots = {1: _free(day, "13:00", "14:00"), 2: _free(day, "16:00", "16:30", UEDA)}
    assert answers == [_stale(own, 3)] * len(answers)
    assert told == [(own, slots[number]) for number in reported]


@pytest.mark.asyncio
async def test_a_change_and_then_a_cancel_by_line_asks_for_each_slot_that_was_held():
    """動かしたあと取り消した：動かす前の枠と、取り消したときの枠は別のもの。報告が来た方だけを1件ずつ（CD81 と重ねない）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _change_by_line(sessions, uid, own, day, "16:00")
        await _cancel_by_line(sessions, uid)
        status, nothing_yet = (await _reservation(sessions, own)).status, await _told(sessions, RELEASE)
        old = [await _report(sessions, own), await _report(sessions, own)]
        after_old = await _told(sessions, RELEASE)
        await _report(sessions, f"{own}-2")
        await _report(sessions, f"{own}-2")
        told = await _told(sessions, RELEASE)

    assert (status, nothing_yet) == ("CANCELLED", [])
    assert old == [_stale(own, 2)] * 2
    assert after_old == [(own, _free(day, "13:00", "14:00"))]
    assert told == after_old + [(own, _free(day, "16:00", "17:00"))]


@pytest.mark.parametrize("how", ["held", "held_by_a_person", "came_from_hotpepper", "only_the_length", "marked_by_a_person"])
@pytest.mark.asyncio
async def test_an_old_report_makes_no_second_or_needless_notice(how):
    """押さえ済みで動かした（「予約の変更」の文に書いた・CD68）・ホットペッパーから来た予約・分数だけの変更・人の「押さえ済み」。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        if how in ("held", "held_by_a_person"):
            await _held(sessions, own, by="rpa" if how == "held" else "human")
        if how == "came_from_hotpepper":
            await _held(sessions, own, channel="HOTPEPPER")
        if how == "came_from_hotpepper":  # F14：LINE からは動かさない（動かす所そのものが断る）
            with pytest.raises(HotpepperBookingError):
                await _move(sessions, own, day, "16:00", by_line=True)
        elif how == "only_the_length":
            await _move(sessions, own, day, "13:00", by_line=True, minutes=30)
        else:
            await _move(sessions, own, day, "16:00", by_line=True)
        answer = await _report(sessions, own, by="human" if how == "marked_by_a_person" else "rpa")
        told = await _told(sessions, RELEASE)
        changed = await _told(sessions, "reservation_changed")

    assert answer["status"] == ("stale" if how in ("held", "held_by_a_person") else "ok")
    assert told == []
    assert len(changed) == (0 if how == "came_from_hotpepper" else 1)
    assert [FREE_THE_SLOT in body for _id, body in changed] == [how in ("held", "held_by_a_person")] * len(changed)


@pytest.mark.parametrize("how", ["reschedule", "screen", "transfer", "approve"])
@pytest.mark.asyncio
async def test_a_move_by_the_staff_does_not_ask_when_the_old_report_comes(how):
    """予約表で動かした・担当の振替・変更の承認：スタッフは自分で古い枠を空けられる。知らせを足さない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        if how == "reschedule":
            await _move(sessions, own, day, "16:00", by_line=False)
        elif how == "screen":
            await staff_moves(sessions, own, day, "16:00")
        elif how == "transfer":
            assert isinstance(await _transfer(sessions, own, ids["ueda"]), dict)
        else:
            await _change_and_approve(sessions, own, day, "16:00")
        answer = await _report(sessions, own)
        told = await _told(sessions, RELEASE)

    assert answer == (_stale(own, 2) if how in ("reschedule", "screen") else {"status": "ok", "reservation_id": own})
    assert told == []


@pytest.mark.parametrize("line_first", [True, False])
@pytest.mark.asyncio
async def test_when_both_moved_it_only_the_slot_left_by_line_is_asked(line_first):
    """LINE とスタッフの両方が動かした：知らせるのは、LINE で動かす前の枠の報告が来たときだけ。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _move(sessions, own, day, "16:00", by_line=line_first)
        await _move(sessions, own, day, "18:00", by_line=not line_first)
        for key in (own, f"{own}-2"):
            assert await _report(sessions, key) == _stale(own, 3)
        told = await _told(sessions, RELEASE)

    assert told == [(own, _free(day, "13:00", "14:00") if line_first else _free(day, "16:00", "17:00"))]


@pytest.mark.asyncio
async def test_a_slot_the_reservation_came_back_to_is_not_asked_to_be_freed():
    """動かしたあと元の枠へ戻した：報告の来た枠は今の予約の枠なので「空けてください」と言わない。離れた方の枠は言う。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _move(sessions, own, day, "16:00", by_line=True)
        await _move(sessions, own, day, "13:00", by_line=True)
        answer = await _report(sessions, own)
        came_back = await _told(sessions, RELEASE)
        await _report(sessions, f"{own}-2")
        told = await _told(sessions, RELEASE)

    assert answer == _stale(own, 3)
    assert came_back == []
    assert told == [(own, _free(day, "16:00", "17:00"))]


@pytest.mark.parametrize("how", ["transfer", "approve"])
@pytest.mark.asyncio
async def test_a_slot_the_staff_put_it_back_to_is_not_asked_to_be_freed(how):
    """LINE で動かしたあと、スタッフが元の枠へ戻した（予約は作り直しで番号が変わる）：報告の来た枠は、いま生きている予約の枠。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        if how == "transfer":
            await _move(sessions, own, day, "13:00", ids["ueda"], by_line=True)
            assert isinstance(await _transfer(sessions, own, ids["tokita"]), dict)
        else:
            await _move(sessions, own, day, "16:00", by_line=True)
            await _change_and_approve(sessions, own, day, "13:00")
        answer = await _report(sessions, own)
        told = await _told(sessions, RELEASE)

    assert answer == _stale(own, 2)
    assert told == []


@pytest.mark.asyncio
async def test_a_slot_it_came_back_to_is_asked_when_the_reservation_was_cancelled_after_that():
    """元の枠へ戻したあと LINE で取り消した：その枠を使う予約はもう無い。遅れて来た報告で知らせる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _move(sessions, own, day, "16:00", by_line=True)
        await _move(sessions, own, day, "13:00", by_line=True)
        await _cancel_by_line(sessions, uid)
        await _report(sessions, own)
        told = await _told(sessions, RELEASE)

    assert told == [(own, _free(day, "13:00", "14:00"))]


@pytest.mark.parametrize("first", ["report", "change"])
@pytest.mark.asyncio
async def test_a_report_and_a_line_change_at_the_same_time_tell_the_old_slot_once(first):
    """報告と LINE の変更が同時：あとの方が先の方の結果を見る。古い枠の知らせはどちらか1つに1回だけ。動いた先を押さえ済みにしない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        async with sessions() as db:
            # 先の方は、書いたあと確定する直前で止まっている
            if first == "report":
                reservation = await db.get(Reservation, own)
                reservation.hotpepper_synced, reservation.synced_by = True, "rpa"
                await db.flush()
                later = asyncio.create_task(_move(sessions, own, day, "16:00", by_line=True))
                await asyncio.sleep(0.7)
                await db.commit()
            else:
                commit = db.commit

                async def wait_then_commit():
                    await asyncio.sleep(0.7)
                    await commit()

                with patch.object(db, "commit", wait_then_commit):
                    moving = asyncio.create_task(reservation_service.reschedule_reservation(
                        db, own, _at(day, "16:00"), _at(day, "17:00"), changed_by_line=True
                    ))
                    await asyncio.sleep(0.3)
                    later = asyncio.create_task(_report(sessions, own))
                    await moving
        answer = await asyncio.wait_for(later, 20)
        after = await _reservation(sessions, own)
        told = await _told(sessions, RELEASE)
        changed = await _told(sessions, "reservation_changed")

    assert (after.start_time, after.hotpepper_synced, after.synced_by) == (_at(day, "16:00"), False, None)
    if first == "report":
        assert told == []
        assert changed[0][1].split("\n")[1:] == [f"元の枠 {_slot(day, '13:00', '14:00')}：{FREE_THE_SLOT}"]
    else:
        assert answer == _stale(own, 2)
        assert told == [(own, _free(day, "13:00", "14:00"))]
        assert FREE_THE_SLOT not in changed[0][1]


# ─── 空ける枠に、もう別の予約が入っている（CD120） ───


@pytest.mark.parametrize("start", ["13:00", "13:30"])
@pytest.mark.parametrize("how", ["late_cancel", "late_move", "cancel", "move"])
@pytest.mark.asyncio
async def test_a_slot_another_booking_already_uses_is_not_asked_to_be_freed(how, start):
    """空けると、院の予約が入っている時間がホットペッパーで空きに見える。担当が違えば別の枠なので、いつもどおり知らせる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        late = how.startswith("late_")
        if not late:
            await _held(sessions, own)
            other = await _book(sessions, await _another_patient(sessions), ids["tokita"], day, start)
        if how.endswith("cancel"):
            await _cancel_by_line(sessions, uid)
        else:
            await _change_by_line(sessions, uid, own, day, "16:00")
        if late:
            other = await _book(sessions, await _another_patient(sessions), ids["tokita"], day, start)
            await _report(sessions, own)
        told = await _told(sessions, RELEASE)
        changed = [message for _own, message in await _told(sessions, "reservation_changed")]
        after = await _reservation(sessions, own)

    assert other != own
    assert (after.status == "CANCELLED") if how.endswith("cancel") else (after.start_time == _at(day, "16:00"))
    assert told == [] and not any(FREE_THE_SLOT in message for message in changed), (told, changed)


@pytest.mark.parametrize("case", ["other_practitioner", "right_after", "cancelled"])
@pytest.mark.asyncio
async def test_a_booking_outside_the_slot_does_not_hide_the_notice(case):
    async with clinic() as (sessions, ids):
        day = _day(9)
        own = await _cancelled_before_the_hold(sessions, ids, day)
        practitioner = ids["ueda"] if case == "other_practitioner" else ids["tokita"]
        other = await _book(
            sessions, await _another_patient(sessions), practitioner, day, "14:00" if case == "right_after" else "13:00"
        )
        if case == "cancelled":
            async with sessions() as db:
                await reservation_service.transition_status(db, other, "CANCELLED")
                await db.commit()
        await _report(sessions, own)
        told = await _told(sessions, RELEASE)

    assert told == [(own, _free(day, "13:00", "14:00"))]
