"""LINE自動予約：確認の間に院の側が予約を動かした・聞き直しのあとに前の［はい］が届いた・おわびも届かなかった、の隣の場面を固定する。

test_line_robust_real_db.py と同じ受信箱と本物の PostgreSQL を通す（道具もそこから借りる）。
正解は docs/line-autopilot/01_正解の一覧.md（原則1・A8・B1・D8・F2・Q35）。
"""
from __future__ import annotations

import time as time_module
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, update

from app.api import line
from app.models.line_webhook_event import LineWebhookEvent
from app.models.notification_log import NotificationLog
from app.models.patient import Patient
from app.models.reservation import Reservation
from app.services import line_inbox
from app.services.line_debounce import is_duplicate_message
from app.utils import datetime_jst
from tests.test_line_change_buttons_real_db import _reserve, _set_usual, _setup
from tests.test_line_change_cancel_real_db import (
    _at,
    _book,
    _buttons,
    _day,
    _patient,
    _reservation,
    _set_state,
    _state,
    clinic,
    send,
    tap,
)
from tests.test_line_robust_real_db import (
    ADMIN,
    Inbox,
    _ask_both,
    _ask_cancel,
    _ask_change,
    _ask_new,
    _confirmed,
    _data,
    _fail_times,
    _fill,
    _joined,
    _staff_moves,
    _stamp,
    _undelivered_notices,
)


# ─── d：頼まれた所だけを変える（院の側が動かした所は、院の側の決めのまま） ───


async def _staff_edits(sessions, reservation_id: int, **values) -> None:
    async with sessions() as db:
        reservation = await db.get(Reservation, reservation_id)
        for key, value in values.items():
            setattr(reservation, key, value)
        await db.commit()


async def _ask_menu_change(box: Inbox, uid: str, reservation_id: int) -> list[dict]:
    """「メニューを変えたい」→ 自費診療、で、メニューだけの変更の確認まで進める。"""
    await _set_state(box.sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": reservation_id})
    await box.tap(uid, "action=change_item&item=menu")
    sent = await box.tap(uid, "action=change_menu&kind=self")
    assert (await _state(box.sessions, uid))["mode"] == "autopilot_change_confirm", _joined(sent)
    return sent


@pytest.mark.asyncio
async def test_a_menu_change_keeps_the_time_the_staff_moved_it_to():
    """メニューだけの変更の確認中に、院の側が 13:00 → 14:00 に動かした：頼まれていない時刻は戻さない。
    今の日時を伝えて確認し直し、［はい］で 14:00 のままメニューだけ変わる（B1・F2）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "13:00", 60, menus["insurance"])
        box = Inbox(sessions)
        asked = await _ask_menu_change(box, uid, own)
        await _staff_moves(sessions, own, day, "14:00")
        sent = await box.tap(uid, _data(asked, "はい"))
        assert (await _reservation(sessions, own)).start_time == _at(day, "14:00"), _joined(sent)
        done = await box.tap(uid, _data(sent, "はい"))
        after = await _reservation(sessions, own)

    assert "14:00" in _joined(sent), _joined(sent)
    assert after.start_time == _at(day, "14:00"), f"{_joined(sent)}\n→ {_joined(done)}"
    assert after.end_time == _at(day, "15:00")
    assert after.menu_id == menus["muscle"]


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["practitioner", "length"])
async def test_a_change_does_not_silently_undo_what_the_staff_changed(edit):
    """メニューだけの変更の確認中に、院の側が担当・施術時間だけを変えた（開始は同じ）：黙って元へ戻さない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "13:00", 60, menus["insurance"])
        box = Inbox(sessions)
        asked = await _ask_menu_change(box, uid, own)
        if edit == "practitioner":
            await _staff_edits(sessions, own, practitioner_id=ids["ueda"])
        else:
            await _staff_edits(sessions, own, end_time=_at(day, "14:30"))
        sent = await box.tap(uid, _data(asked, "はい"))
        if (await _state(sessions, uid))["mode"] == "autopilot_change_confirm":
            await box.tap(uid, _data(sent, "はい"))
        after = await _reservation(sessions, own)

    assert after.menu_id == menus["muscle"]
    assert after.practitioner_id == (ids["ueda"] if edit == "practitioner" else ids["tokita"]), _joined(sent)
    assert after.end_time == _at(day, "14:30" if edit == "length" else "14:00"), _joined(sent)


@pytest.mark.asyncio
async def test_a_time_change_after_the_staff_changed_the_practitioner_is_asked_again():
    """16:00 への変更の確認中に、院の側が担当を時田 → 上田に変えた：見せた担当（時田）で黙って戻さない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        asked = await _ask_change(box, uid, own, day, "16:00")
        await _staff_edits(sessions, own, practitioner_id=ids["ueda"])
        sent = await box.tap(uid, _data(asked, "はい"))
        middle = await _reservation(sessions, own)

        assert (middle.start_time, middle.practitioner_id) == (_at(day, "13:00"), ids["ueda"]), _joined(sent)
        done = await box.tap(uid, _data(sent, "はい"))
        after = await _reservation(sessions, own)

    assert "上田" in _joined(sent) and "16:00" in _joined(sent), _joined(sent)
    assert (after.start_time, after.end_time, after.practitioner_id) == (
        _at(day, "16:00"), _at(day, "17:00"), ids["ueda"]
    ), _joined(done)


@pytest.mark.asyncio
async def test_a_change_to_a_time_the_new_practitioner_is_busy_offers_near_slots_instead_of_asking():
    """16:00 への変更の確認中に、院の側が担当を上田に変え、上田の16時は埋まっている：空いていない枠を確認で出さず、
    近い枠を選んでもらう（D15・F2）。予約は今のまま。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _book(sessions, None, ids["ueda"], day, "16:00")
        box = Inbox(sessions)
        asked = await _ask_change(box, uid, own, day, "16:00")
        await _staff_edits(sessions, own, practitioner_id=ids["ueda"])
        sent = await box.tap(uid, _data(asked, "はい"))
        after = await _reservation(sessions, own)
        mode = (await _state(sessions, uid))["mode"]

    assert (after.start_time, after.practitioner_id) == (_at(day, "13:00"), ids["ueda"])
    assert mode != "autopilot_change_confirm", _joined(sent)
    assert [b for b in _buttons(sent) if b.get("data")], _joined(sent)


@pytest.mark.asyncio
async def test_a_yes_when_the_staff_already_made_the_same_change_does_not_ask_again():
    """16:00 への変更の確認中に、院の側がちょうど同じ 16:00 へ動かした：聞き直さず、変更後の予約を伝える。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        asked = await _ask_change(box, uid, own, day, "16:00")
        await _staff_moves(sessions, own, day, "16:00")
        sent = await box.tap(uid, _data(asked, "はい"))
        after = await _reservation(sessions, own)
        mode = (await _state(sessions, uid))["mode"]

    assert after.start_time == _at(day, "16:00")
    assert mode == "idle" and "16:00" in _joined(sent), _joined(sent)


@pytest.mark.asyncio
async def test_a_question_sent_before_the_update_still_works():
    """元の終了・担当を覚えていない下書き（作りを変える前に出した確認）でも、［はい］はそのまま通る。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        asked = await _ask_change(box, uid, own, day, "16:00")
        draft = (await _state(sessions, uid))["draft"]
        old = {k: v for k, v in draft.items() if k not in (
            "autopilot_change_original_end_iso", "autopilot_change_original_practitioner_id"
        )}
        assert len(old) == len(draft) - 2
        await _set_state(sessions, uid, "autopilot_change_confirm", old)
        sent = await box.tap(uid, _data(asked, "はい"))
        after = await _reservation(sessions, own)

    assert after.start_time == _at(day, "16:00"), _joined(sent)


# ─── a：聞き直しをはさんだ「両方」の取消 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("between", ["unclear", "staff_moved"])
async def test_an_old_yes_does_not_cancel_a_booking_moved_after_both_were_shown(between):
    """「両方」の確認（1回で2件とも取り消す・Q04・CD62。以前は1件ずつの確認だった）のあとに院の側で動かされた予約は、
    動いた先の日時を見てからの［はい］でだけ取り消す。見せる前に送られた［はい］が2回届いても取り消さない（Q35・B1）。"""
    async with clinic() as (sessions, ids):
        day, other = sorted((_day(9), _day(12)))
        uid, patient_id = await _patient(sessions)
        first = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        rest = await _book(sessions, patient_id, ids["tokita"], other, "15:00")
        box = Inbox(sessions)
        yes = _data(await _ask_both(box, uid), "はい")
        if between == "unclear":
            await box.say(uid, "えーと", {"intent": "other", "has_reservation_intent": False})
        await _staff_moves(sessions, rest, other, "17:00")
        before = len(box.delivered(uid))
        await box.receive(box.event(uid, data=yes), box.event(uid, data=yes))
        await box.work(rounds=2)
        again = box.delivered(uid)[before:]
        middle = [(await _reservation(sessions, rid)).status for rid in (first, rest)]
        await box.receive(box.event(uid, data=_data(again, "はい"), at=time_module.time() + 1))
        await box.work()
        after = [(await _reservation(sessions, rid)).status for rid in (first, rest)]

    assert _stamp(other, "17:00") in _joined(again), _joined(again)
    assert middle == ["CONFIRMED", "CONFIRMED"], _joined(again)
    assert after == ["CANCELLED", "CANCELLED"]


@pytest.mark.asyncio
async def test_an_old_yes_for_another_reservation_does_not_cancel_the_one_being_asked():
    """1件目の取消を聞かれたあとに、別の予約を選び直した：1件目の［はい］が届いても、選び直した予約は取り消さない。"""
    async with clinic() as (sessions, ids):
        day, other = sorted((_day(9), _day(12)))
        uid, patient_id = await _patient(sessions)
        first = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        rest = await _book(sessions, patient_id, ids["tokita"], other, "15:00")
        box = Inbox(sessions)
        await box.say(uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        old = await box.tap(uid, f"action=cancel_select&reservation_id={first}")
        now = await box.tap(uid, f"action=cancel_select&reservation_id={rest}")
        late = await box.tap(uid, _data(old, "はい"))
        statuses = [(await _reservation(sessions, rid)).status for rid in (first, rest)]
        assert statuses == ["CONFIRMED", "CONFIRMED"], _joined(late)
        await box.tap(uid, _data(now, "はい"))
        statuses = [(await _reservation(sessions, rid)).status for rid in (first, rest)]

    assert statuses == ["CONFIRMED", "CANCELLED"]


# ─── d：埋まったあとに選び直した枠は、頼まれた中身のまま入る（D8） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("menu", ["muscle", "none", "homepage"])
async def test_a_slot_picked_after_the_first_one_was_taken_keeps_the_menu_and_the_length(menu):
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        minutes = 60 if menu == "homepage" else 40
        if menu != "none":
            await _set_usual(sessions, patient_id, menus[menu], minutes, ids["tokita"])
        box = Inbox(sessions)
        asked = await box.say(
            uid, f"{day.month}/{day.day}の15時から予約したいです",
            {"intent": "new", "date": day.isoformat(), "time": "15:00"},
        )
        if menu == "muscle":
            # いつものメニューがある人は、先に「いつもの…でよろしいですか」と聞かれる
            asked = await box.tap(uid, _data(asked, "はい"))
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _joined(asked)
        await _fill(sessions, ids, "phone", day, "15:00")
        sent = await box.tap(uid, _data(asked, "はい"))
        choices = [b for b in _buttons(sent) if b.get("data")]
        assert choices, _joined(sent)
        again = await box.tap(uid, choices[0]["data"])
        done = await box.tap(uid, _data(again, "はい"))
        async with sessions() as db:
            rows = list((await db.execute(select(Reservation).where(Reservation.patient_id == patient_id))).scalars())

    assert len(rows) == 1, _joined(done)
    minutes_booked = int((rows[0].end_time - rows[0].start_time).total_seconds() // 60)
    # 来院の記録が無い人は初回の60分。いつものメニューがある人は、いつものメニューと分数のまま
    assert minutes_booked == (minutes if menu == "muscle" else 60), _joined(done)
    assert rows[0].menu_id == (menus["muscle"] if menu == "muscle" else None)
    assert rows[0].color_id is not None
    start = rows[0].start_time.astimezone(_at(day, "15:00").tzinfo)
    assert f"{start:%H:%M}" in _joined(again) and f"{start:%H:%M}" in _joined(done), _joined(done)


# ─── j：おわびも届かない ───


@pytest.mark.asyncio
async def test_when_the_apology_does_not_reach_the_patient_either_it_is_recorded():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        await _ask_new(box, uid, day)
        box.status = lambda kind, to: 200 if to == ADMIN else 429
        await box.receive(box.event(uid, text="はい"))
        with patch("app.api.line.get_request", new=AsyncMock(side_effect=RuntimeError("テストで止める"))):
            await box.work(rounds=line_inbox.MAX_ATTEMPTS + 2)
        told = await _undelivered_notices(sessions)

    assert len(told) == 1, told


@pytest.mark.asyncio
async def test_two_failed_messages_in_one_turn_are_reported_once():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, _pid = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        box.status = lambda kind, to: 200 if to == ADMIN else 500
        await box.say(uid, f"{day.month}/{day.day}に予約したいです", {"intent": "new", "date": day.isoformat()})
        told = await _undelivered_notices(sessions)

    assert len(told) == 1, told


# ─── b：文字の「はい」が、状態を書き終えたあとに止まった ───


@pytest.mark.asyncio
@pytest.mark.parametrize("wish", ["new", "change", "cancel"])
async def test_a_yes_in_words_retried_after_the_state_was_cleared_still_gets_the_result(wish):
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        if wish == "new":
            await _ask_new(box, uid, day)
        else:
            own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
            await (_ask_change(box, uid, own, day, "16:00") if wish == "change" else _ask_cancel(box, uid))
        before = len(box.delivered(uid))
        await box.receive(box.event(uid, text="はい"))
        with _fail_times(1, "app.api.line._compose_autopilot_reply"):
            await box.work(rounds=2)
        sent = box.delivered(uid)[before:]
        booked = await _confirmed(sessions, patient_id)

    assert booked == {"new": [f"{day:%m-%d} 15:00"], "change": [f"{day:%m-%d} 16:00"], "cancel": []}[wish]
    assert len(sent) == 1
    assert {"new": "確定", "change": "変更", "cancel": "キャンセル"}[wish] in _joined(sent), _joined(sent)


# ─── A8：自動予約の対象でない人には、済んだ確認の答えも返さない ───


@pytest.mark.asyncio
async def test_a_finished_yes_from_someone_no_longer_on_autopilot_gets_nothing():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        yes = _data(await _ask_new(box, uid, day), "はい")
        await box.tap(uid, yes)
        async with sessions() as db:
            (await db.get(Patient, patient_id)).line_autopilot_enabled = False
            await db.commit()
        late = await box.tap(uid, yes)
        legacy = await tap(sessions, uid, yes)

    assert late == [] and legacy == []


@pytest.mark.asyncio
async def test_the_direct_route_also_answers_a_second_yes_with_the_booked_time():
    """受信箱を通さない経路（切り替えの設定が legacy のとき）でも、2回目の［はい］は済んだ旨を返し、予約は増えない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        asked = await send(
            sessions, uid, f"{day.month}/{day.day}の15時から予約したいです",
            {"intent": "new", "date": day.isoformat(), "time": "15:00"},
        )
        yes = _data(asked, "はい")
        await tap(sessions, uid, yes)
        second = await tap(sessions, uid, yes)
        booked = await _confirmed(sessions, patient_id)

    assert booked == [f"{day:%m-%d} 15:00"]
    assert "確定済み" in _joined(second) and _stamp(day, "15:00") in _joined(second)


# ─── j：返信が失敗して push で届いた返事も、ふつうの返信と同じに扱う ───


def _reply_api_is_down(kind, _to):
    return 400 if kind == "reply" else 200


UNSURE = "その日、行けるか分からないです"


@pytest.mark.asyncio
async def test_the_answer_to_an_unsure_patient_arrives_even_when_the_reply_api_fails():
    """「行けるか分からない」への返事（I6）：返信が失敗したら push で届く。無言にしない（原則1）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        box = Inbox(sessions)
        box.status = _reply_api_is_down
        sent = await box.say(uid, UNSURE, {"intent": "other", "attendance": "unsure"})

    assert len(sent) == 1 and "変更" in _joined(sent), _joined(sent)


@pytest.mark.asyncio
async def test_an_undelivered_answer_to_an_unsure_patient_is_recorded():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        box = Inbox(sessions)
        box.status = lambda kind, to: 200 if to == ADMIN else 429
        await box.say(uid, UNSURE, {"intent": "other", "attendance": "unsure"})
        told = await _undelivered_notices(sessions)

    assert len(told) == 1, told


@pytest.mark.asyncio
@pytest.mark.parametrize("down_at_the_end", [False, True])
async def test_going_back_to_the_question_shows_the_latest_one_even_if_it_was_pushed(down_at_the_end):
    """15時の確認のあと「16時がいい」の確認が push で届いた。「変更したい」→［新しく予約する］で戻るのは16時の確認
    （15時の確認を出し直すと、見せた枠と入る予約が食い違う・D8）。戻るときに返信が失敗しても push で届く。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["ueda"], _day(12), "10:00")
        box = Inbox(sessions)
        await _ask_new(box, uid, day)
        box.status = _reply_api_is_down
        now = await box.say(
            uid, f"やっぱり{day.month}/{day.day}の16時がいいです",
            {"intent": "new", "date": day.isoformat(), "time": "16:00"},
        )
        assert "16:00" in _joined(now), _joined(now)
        box.status = lambda _kind, _to: 200
        entry = await box.say(uid, "変更したい", {"intent": "change", "has_reservation_intent": True})
        if down_at_the_end:
            box.status = _reply_api_is_down
        again = await box.tap(uid, _data(entry, "新しく予約する"))
        assert again, "［新しく予約する］に返事が無い"
        await box.tap(uid, _data(again, "はい"))
        booked = [r for r in await _confirmed(sessions, patient_id) if r != f"{_day(12):%m-%d} 10:00"]

    assert own and "16:00" in _joined(again) and "15:00" not in _joined(again), _joined(again)
    assert booked == [f"{day:%m-%d} 16:00"]


# ─── e：予約がたくさんある人 ───


@pytest.mark.asyncio
async def test_asking_about_reservations_lists_all_of_them():
    """「予約いつですか」に、近い3件だけを「承っているご予約」として答えない（入っている予約は全部挙げる・B1）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        days = sorted({_day(n) for n in range(3, 20, 2)})[:6]
        for day in days:
            await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        sent = await box.say(uid, "私の予約っていつ入ってますか？", {"intent": "question"})

    missing = [f"{day}" for day in days if day.isoformat() not in _joined(sent)]
    assert len(days) == 6 and not missing, f"{missing}\n{_joined(sent)}"


# ─── b：処理の途中でサーバーごと止まり続けた1通 ───


async def _stop_in_the_middle(sessions, box, event: dict, times: int = line_inbox.MAX_ATTEMPTS) -> None:
    """1通を受け取り、処理を始めたところで止まる、を times 回くり返す（失敗の記録も残らない止まり方）。"""
    long_ago = datetime_jst.now_jst() - timedelta(minutes=line_inbox.STALE_PROCESSING_MINUTES + 1)
    await box.receive(event)
    for _ in range(times):
        async with sessions() as db:
            assert len(await line_inbox.claim_pending_events(db)) == 1
            await db.execute(update(LineWebhookEvent).values(updated_at=long_ago))
            await db.commit()


async def _manual_notices(sessions) -> list[str]:
    async with sessions() as db:
        rows = await db.execute(select(NotificationLog).where(NotificationLog.event_type == "line_manual_mode"))
        return [row.message for row in rows.scalars().all()]


@pytest.mark.asyncio
async def test_a_message_given_up_after_repeated_stops_is_recorded_once_and_the_next_one_is_answered():
    """やり直しの上限に達した1通は、返事が無いまま終わらせず、画面の通知に1件だけ残す。次の1通はふつうに返す。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        await _stop_in_the_middle(sessions, box, box.event(uid, text="明日の15時"))
        await box.work(rounds=2)
        told = await _manual_notices(sessions)
        async with sessions() as db:
            statuses = [row.status for row in (await db.execute(select(LineWebhookEvent))).scalars().all()]
        after = await box.say(uid, "予約したい", {"intent": "new"})

    assert statuses == ["failed"]
    assert len(told) == 1 and str(patient_id) in told[0], told
    assert uid not in told[0] and "明日の15時" not in told[0]
    assert len(box.to_admin()) == 1
    assert after


@pytest.mark.asyncio
async def test_a_message_that_can_still_be_retried_is_not_recorded_as_given_up():
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        box.parses["予約したい"] = {"intent": "new"}
        await _stop_in_the_middle(sessions, box, box.event(uid, text="予約したい"), times=2)
        await box.work(rounds=2)
        told = await _manual_notices(sessions)
        sent = box.delivered(uid)

    assert told == [] and len(sent) == 1


@pytest.mark.asyncio
async def test_a_given_up_message_from_someone_not_on_autopilot_leaves_nothing():
    """自動予約の対象でない人の1通には、通知も残さない（A8）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        async with sessions() as db:
            (await db.get(Patient, patient_id)).line_autopilot_enabled = False
            await db.commit()
        box = Inbox(sessions)
        await _stop_in_the_middle(sessions, box, box.event(uid, text="こんにちは"))
        await box.work(rounds=2)
        told = await _manual_notices(sessions)

    assert told == [] and box.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("replied", [False, True])
async def test_a_retry_is_not_dropped_as_a_repeat_of_itself(replied):
    """続けて届いた同じ内容を1回にまとめる印は、返事の前に止まった1通のやり直しには効かせない（返事が無いまま終わらない）。
    返事を出したあとに止まったなら、印は残す（同じ返事を2回出さない）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        repeats = []

        async def handler(_event, _db):
            repeats.append(is_duplicate_message(uid, "non_text", scope="non_text"))
            if len(repeats) == 1:
                if replied:
                    await line.reply_to_line("token", "文字でお送りください。")
                raise RuntimeError("テストで止める")

        await box.receive(box.event(uid, text="（文字でない受信の代わり）"))
        with patch("app.api.line._dispatch_line_event", new=handler):
            await box.work(rounds=3)

    assert repeats == [False, replied]
