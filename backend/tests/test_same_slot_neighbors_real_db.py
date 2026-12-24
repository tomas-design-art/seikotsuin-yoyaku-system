"""同じ枠の鍵を取る道の「隣」で起きることを固定する（本物の PostgreSQL・2つの接続を同時に走らせる）。

鍵を待つ間に、予約がほかの人の手で動いた・終わった・取り込まれたとき。
正解は docs/line-autopilot/01_正解の一覧.md（B1・D9）と 03_場面と言い方の正誤表.md（CD29）。
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import func, select, text

from app.models.notification_log import NotificationLog
from app.models.reservation import Reservation
from app.models.patient import Patient
from app.services import hold_expiration, hotpepper_mail, slot_guard
from app.services.reservation_service import handle_change_approve, transition_status
from app.utils.datetime_jst import now_jst
from tests.test_hotpepper_line_overlap_real_db import _mail
from tests.test_line_change_cancel_real_db import _at, _book, _day, _reservation, clinic
from tests.test_same_slot_at_once_real_db import (
    _active,
    _another_patient,
    _bulk,
    _doubled,
    _hours,
    _move,
    _request_change,
    _result,
    _weekly,
)


# ─── 鍵を待つ間に、別の担当へ移された予約 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["drag", "change_request"])
async def test_a_time_only_change_follows_the_practitioner_the_booking_was_moved_to_meanwhile(how):
    """時刻だけの変更（担当は送られない）が鍵を待つ間に、別の画面が予約を別の担当へ移した。元の担当へ戻さない。

    元の担当が休みになって移した、ということがある。黙って戻すと、休みの担当に予約が残る。
    """
    async with clinic() as (sessions, ids):
        day = _day(9)
        own = await _book(sessions, await _another_patient(sessions), ids["tokita"], day, "13:00")
        async with sessions() as moving:
            await slot_guard.lock_booking_slots(moving, practitioner_ids=[ids["tokita"], ids["ueda"]])
            (await moving.get(Reservation, own)).practitioner_id = ids["ueda"]
            await moving.flush()
            change = asyncio.create_task(
                _move(sessions, own, None, day, "17:00") if how == "drag"
                else _request_change(sessions, own, None, day, "17:00")
            )
            await asyncio.sleep(0.5)  # 元の担当の鍵を待っている
            assert not change.done()
            await moving.commit()
            answer = await asyncio.wait_for(change, 10)
        [at_five] = [r for r in await _active(sessions) if _hours(r) == "17:00"]

    assert isinstance(answer, dict), answer
    assert at_five.practitioner_id == ids["ueda"]


# ─── 予約に結びつく記録（通知・チャット）を書いている途中の処理 ───


@pytest.mark.asyncio
async def test_a_change_does_not_wait_for_a_record_being_written_about_the_booking():
    """予約に結びつく記録を書いただけの処理が確定する前でも、予約は動かせる。

    チャットは、予約と結びつけた会話の記録を書いたまま、次の返事（Gemini）を待つことがある。
    そこで待つと、担当の枠の鍵を持ったまま待つことになり、同じ担当の予約が全部止まる。
    """
    async with clinic() as (sessions, ids):
        day = _day(9)
        own = await _book(sessions, await _another_patient(sessions), ids["tokita"], day, "13:00")
        async with sessions() as chatting:
            chatting.add(NotificationLog(event_type="見本", message="見本", reservation_id=own))
            await chatting.flush()
            moved = await asyncio.wait_for(_move(sessions, own, ids["tokita"], day, "16:00"), 5)
            await chatting.commit()

    assert isinstance(moved, dict), moved


# ─── 確保の期限切れ（1分ごとの処理）と、確定・承認 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["confirm", "approve"])
async def test_a_hold_confirmed_while_the_expiry_job_runs_is_not_expired_afterwards(how):
    """期限切れの処理が確保を読んだあと・書く前に、スタッフが確定（承認）した。確定した予約を、あとから期限切れにしない。

    どちらが先でもよい。「確定しました」と答えた予約が、予約表から消えていてはいけない。
    承認は、期限の過ぎた確保を確定しなくなった（409。CD76・Claude Code が 2026-12-23 に決めたこと）ので、断った扱いで見る。
    """
    async with clinic() as (sessions, ids):
        day = _day(9)
        patient_id = await _another_patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        hold_id = (await _request_change(sessions, own, None, day, "16:00"))["hold_reservation"]["id"]
        async with sessions() as db:
            (await db.get(Reservation, hold_id)).hold_expires_at = now_jst() - timedelta(seconds=1)
            await db.commit()

        async def by_staff():
            async with sessions() as db:
                if how == "approve":
                    return await _result(handle_change_approve(db, own))
                confirmed = await _result(transition_status(db, hold_id, "CONFIRMED"))
                await db.commit()
                return confirmed

        staff: list[asyncio.Task] = []
        write_notice = hold_expiration.create_notification

        async def slowly(*args, **kwargs):
            """期限切れの処理が、確保を読んだあと・書き終わる前。"""
            staff.append(asyncio.create_task(by_staff()))
            await asyncio.wait(staff, timeout=0.7)
            return await write_notice(*args, **kwargs)

        with (
            patch("app.services.hold_expiration.async_session", sessions),
            patch("app.services.hold_expiration.create_notification", new=slowly),
        ):
            await hold_expiration.expire_holds()
        answer = await asyncio.wait_for(staff[0], 10)
        hold = await _reservation(sessions, hold_id)

    said_confirmed = answer not in (400, 409)
    assert how == "confirm" or answer == 409, answer
    assert (hold.status == "CONFIRMED") == said_confirmed, (hold.status, answer)


# ─── 同じホットペッパーのメールを、2つの処理が同時に取り込む ───


@pytest.mark.asyncio
async def test_one_hotpepper_mail_imported_twice_at_once_makes_one_booking_and_no_error():
    """定期の取り込みと「今すぐ取り込み」が同じメールを同時に読んだ。予約は1件で、後の側は取り込み済みとして終わる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        async with sessions() as writing:
            # 2つとも「まだ取り込んでいない」と読んだあとに進むよう、担当の枠を先に押さえておく
            await slot_guard.lock_booking_slots(writing, practitioner_ids=ids.values())
            both = [asyncio.create_task(_mail(sessions, day, "15:00", name="見本 花子")) for _ in range(2)]
            await asyncio.sleep(0.7)
            await writing.commit()
        results = await asyncio.wait_for(asyncio.gather(*both, return_exceptions=True), 10)
        rows = await _active(sessions)
        async with sessions() as db:
            notices = await db.scalar(select(func.count()).select_from(NotificationLog))

    assert sorted(r["status"] if isinstance(r, dict) else repr(r)[:80] for r in results) == ["created", "skipped"]
    assert len(rows) == 1
    assert notices == 1


@pytest.mark.asyncio
async def test_a_change_mail_that_waited_for_the_same_booking_being_imported_still_moves_it():
    """予約のメールを取り込んでいる途中に、同じ予約の変更のメールを別の処理が取り込んだ。変更の時刻が残る。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        written, go = asyncio.Event(), asyncio.Event()
        write_notice = hotpepper_mail.create_notification

        async def before_commit(*args, **kwargs):
            if not written.is_set():
                written.set()
                await go.wait()
            return await write_notice(*args, **kwargs)

        with patch("app.services.hotpepper_mail.create_notification", new=before_commit):
            created = asyncio.create_task(_mail(sessions, day, "15:00", name="見本 花子"))
            await asyncio.wait_for(written.wait(), 10)
            changed = asyncio.create_task(_mail(sessions, day, "17:00", name="見本 花子", event="changed"))
            await asyncio.sleep(0.5)  # 「まだ登録が無い」と読んで、鍵を待っている
            go.set()
            results = await asyncio.wait_for(asyncio.gather(created, changed, return_exceptions=True), 10)
        rows = await _active(sessions)

    assert [r["status"] if isinstance(r, dict) else repr(r)[:80] for r in results] == ["created", "changed"]
    assert [_hours(r) for r in rows] == ["17:00"]


@pytest.mark.asyncio
async def test_a_hotpepper_change_to_a_slot_taken_at_its_own_practitioner_moves_to_the_other_one():
    """変更先の時間は今の担当が埋まっていて、別の担当が空いている。取り込みは止まらず、空いている担当へ動く。

    「同じ担当の重なりを断る」制約（最初の移行 001）があっても、書きかけの「新しい時刻＋前の担当」で止まらない。
    """
    async with clinic() as (sessions, ids):
        day = _day(9)
        async with sessions() as db:
            await db.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gist SCHEMA public"))
            await db.execute(text(
                "ALTER TABLE reservations ADD CONSTRAINT no_overlap EXCLUDE USING gist "
                "(practitioner_id public.gist_int4_ops WITH =, tstzrange(start_time, end_time) WITH &&) "
                "WHERE (status IN ('CONFIRMED', 'HOLD', 'PENDING'))"
            ))
            await db.commit()
        own = (await _mail(sessions, day, "15:00", name="見本 花子"))["reservation_id"]
        before = (await _reservation(sessions, own)).practitioner_id
        [other] = {ids["tokita"], ids["ueda"]} - {before}
        await _book(sessions, None, before, day, "17:00")
        result = await _result(_mail(sessions, day, "17:00", name="見本 花子", event="changed"))
        after = await _reservation(sessions, own)

    assert result["status"] == "changed"
    assert (_hours(after), after.practitioner_id) == ("17:00", other)


# ─── まとめての予約と、担当を自動で選ぶ予約（行き詰まり） ───


@pytest.mark.asyncio
async def test_a_series_and_an_import_that_fills_in_the_patient_number_do_not_get_stuck():
    """同じ患者さんの、繰り返しの予約の登録と、患者番号を補う取り込みが同時。待ち合って片方が落ちない。

    取り込みは担当の枠を押さえてから患者さんの行を書く。繰り返しの登録が、患者さんに結びつく行を先に書いてから
    担当の枠を待つと、お互いを待つ。
    """
    async with clinic() as (sessions, ids):
        day = _day(9)
        patient_id = await _another_patient(sessions, "見本 花子")
        find_patient = hotpepper_mail._find_or_create_patient
        locked = asyncio.Event()

        async def slowly(*args, **kwargs):
            """取り込みが、担当の枠を押さえたあと・患者さんの行を書く前。"""
            locked.set()
            await asyncio.sleep(0.7)
            return await find_patient(*args, **kwargs)

        with patch("app.services.hotpepper_mail._find_or_create_patient", new=slowly):
            mail = asyncio.create_task(_mail(sessions, day, "10:00", name="見本 花子"))
            await asyncio.wait_for(locked.wait(), 10)
            series = asyncio.create_task(_bulk(sessions, _weekly(patient_id, ids["tokita"], day, "15:00", count=1)))
            results = await asyncio.wait_for(asyncio.gather(mail, series, return_exceptions=True), 20)
        async with sessions() as db:
            number = (await db.get(Patient, patient_id)).patient_number

    assert not [repr(r)[:120] for r in results if isinstance(r, BaseException)]
    assert results[0]["status"] == "created" and results[1].created_count == 1
    assert number
