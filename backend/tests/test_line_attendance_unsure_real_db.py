"""LINE自動予約：意味でしか分からない連絡（遅れる・行けない・変えたい、のどれとも言い切れない）を、
本物の PostgreSQL と実際のメッセージ処理で固定する（新しい決め I6・A91〜A93・CD03・旅 J34。オーナー 2026-12-16）。

決めごと（CD03）：
  - 意味は AI（Gemini）が読む。ここでは「AIが意味を読めた」ときの値（attendance）を渡す。単語の当てはめでは決めない
  - 予約がある人：共感の一言のあと、すでにあるご予約の変更を希望するかを聞き返す。予約表は動かさない・下書きを作らない・
    分からない返事の回数に数えない。行けない様子があれば取消もできることを添える
  - 変更の途中：「変更を希望するか」は聞かず、今の変更で時間をずらせることを伝え、今の質問を出し直す
  - 予約が無く日時の入った下書きがある：今取ろうとしている予約の時間を変えるかを聞く（電話にしない）
  - 予約が無く下書きも無い：共感の一言と医院への電話の案内だけ
  - 「やっぱり予定どおり行ける」：聞き返しのあとなら承知した旨を返す（予約はそのまま・手続きの途中なら今の質問を出し直す）

見るのは返信の文面ではなく、予約表と会話の状態。文面で見るのは骨格に入れた事実（日時・電話の案内）だけ。
"""
from __future__ import annotations

import pytest

from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import _day, _patient, _set_state, _state, clinic, send
from tests.test_line_confirm_and_buttons_real_db import _text, say
from tests.test_line_menu_real_db import _reservations

UNSURE = {"intent": "other", "has_reservation_intent": False, "attendance": "unsure"}
UNSURE_ABSENT = {"intent": "other", "has_reservation_intent": False, "attendance": "unsure_absent"}
BACK_OK = {"intent": "other", "has_reservation_intent": False, "attendance": "ok"}


async def _with_reservation(sessions, ids):
    day = _day()
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    rid = await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"], menus["self_pay_color"])
    return uid, patient_id, rid, day


def _same(before, after) -> bool:
    return (before.start_time, before.end_time, before.practitioner_id, before.status) == (
        after.start_time, after.end_time, after.practitioner_id, after.status,
    )


async def _failures(sessions, uid: str) -> int:
    from app.services.line_state import FAILURE_KEY

    record = (await _state(sessions, uid))["context_data"].get(FAILURE_KEY) or {}
    return int(record.get("count") or 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("parse, message", [
    (UNSURE, "電車が止まってて間に合わないかも"),
    (UNSURE, "子どもが熱を出して"),
    (UNSURE_ABSENT, "行けないかもしれないです"),
])
async def test_a_patient_with_a_reservation_is_asked_whether_to_change_it(parse, message):
    """旅 J34：共感のあと「ご予約の変更をご希望ですか」と聞き返す。予約は動かさず、下書きも作らない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, rid, day = await _with_reservation(sessions, ids)
        before = await _get(sessions, rid)
        sent, _ = await say(sessions, uid, message, parse)
        shown = _text(sent)
        state = await _state(sessions, uid)
        after = await _get(sessions, rid)
        failures = await _failures(sessions, uid)

    assert "変更" in shown and "ご希望" in shown, shown
    assert f"{day:%Y/%m/%d} 11:00" in shown, shown
    assert "お電話" not in shown and "やり直" not in shown, shown
    if parse is UNSURE_ABSENT:
        assert "取消" in shown or "キャンセル" in shown, shown
    assert _same(before, after)
    assert state["draft"] == {}, "聞き返しの時点で下書きを作った"
    assert failures == 0, "分からない返事の回数に数えた"


@pytest.mark.asyncio
async def test_going_as_planned_after_the_question_ends_it_and_keeps_the_reservation():
    """旅 J34 の2通目（A93）：承知した旨を返し、予約はそのまま。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, rid, day = await _with_reservation(sessions, ids)
        before = await _get(sessions, rid)
        await say(sessions, uid, "電車が止まってて間に合わないかも", UNSURE)
        sent, _ = await say(sessions, uid, "やっぱり予定どおり行けます", BACK_OK)
        shown = _text(sent)
        after = await _get(sessions, rid)
        state = await _state(sessions, uid)

    assert sent, "聞き返しへの答えに何も返さなかった"
    assert "承知" in shown or "かしこまり" in shown, shown
    assert f"{day:%Y/%m/%d} 11:00" in shown, shown
    assert _same(before, after)
    assert state["draft"] == {} and "i6_pending" not in state["context_data"]


@pytest.mark.asyncio
async def test_wanting_to_change_after_the_question_starts_the_change():
    async with clinic() as (sessions, ids):
        uid, _patient_id, rid, _day_ = await _with_reservation(sessions, ids)
        before = await _get(sessions, rid)
        await say(sessions, uid, "電車が止まってて間に合わないかも", UNSURE)
        sent, _ = await say(sessions, uid, "はい、変更したいです", {"intent": "change", "polarity": "affirmative"})
        mode = (await _state(sessions, uid))["mode"]
        after = await _get(sessions, rid)

    assert mode.startswith("autopilot_change"), mode
    assert "変更" in _text(sent) or sent
    assert _same(before, after), "聞き返しに答えただけで予約が動いた"


@pytest.mark.asyncio
async def test_cancelling_after_the_question_goes_to_the_cancel_confirmation_not_straight_to_cancel():
    async with clinic() as (sessions, ids):
        uid, _patient_id, rid, _day_ = await _with_reservation(sessions, ids)
        before = await _get(sessions, rid)
        await say(sessions, uid, "その日ちょっと厳しくなりました", UNSURE_ABSENT)
        await say(sessions, uid, "キャンセルでお願いします", {"intent": "cancel"})
        mode = (await _state(sessions, uid))["mode"]
        after = await _get(sessions, rid)

    assert mode == "autopilot_cancel_confirm", mode
    assert _same(before, after)


@pytest.mark.asyncio
async def test_without_a_reservation_or_a_draft_it_is_empathy_and_the_phone_only():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        sent, _ = await say(sessions, uid, "電車が止まってて間に合わないかも", UNSURE)
        shown = _text(sent)
        state = await _state(sessions, uid)
        booked = await _reservations(sessions, patient_id)
        failures = await _failures(sessions, uid)

    assert "お電話" in shown, shown
    assert "変更をご希望" not in shown and "ご予約の変更" not in shown, shown
    assert booked == [] and state["draft"] == {}
    assert failures == 0


@pytest.mark.asyncio
async def test_going_as_planned_without_having_been_asked_gets_no_reply():
    """聞き返しをしていない場面の「予定どおり行けます」は、ただの相づち（A43 と同じ・返信しない）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, rid, _day_ = await _with_reservation(sessions, ids)
        before = await _get(sessions, rid)
        sent, _ = await say(sessions, uid, "やっぱり予定どおり行けます", BACK_OK)
        after = await _get(sessions, rid)

    assert not sent
    assert _same(before, after)


@pytest.mark.asyncio
async def test_during_a_new_booking_the_current_question_waits_and_is_asked_again_after_the_answer():
    """新しい予約の確認の途中：今の確認は出し直さず、聞き返しの返事を待つ（下書きは残す）。
    「予定どおり行ける」と答えたら、承知した旨のあと、さっきの確認を出し直す。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, rid, day = await _with_reservation(sessions, ids)
        other = _day(9)
        asked, _ = await say(sessions, uid, f"{other.month}/{other.day}の15時から予約したいです",
                             {"intent": "new", "date": other.isoformat(), "time": "15:00"})
        mode_before = (await _state(sessions, uid))["mode"]
        draft_before = (await _state(sessions, uid))["draft"]
        confirm_text = _text(asked)

        sent, _ = await say(sessions, uid, "電車が止まってて間に合わないかも", UNSURE)
        mid = await _state(sessions, uid)
        assert "変更" in _text(sent) and "ご希望" in _text(sent)
        assert mid["mode"] == mode_before and mid["draft"] == draft_before, "聞き返しで今の手続きの状態を変えた"
        assert confirm_text.splitlines()[0] not in _text(sent), "今の確認をそのまま出し直した"

        sent, _ = await say(sessions, uid, "やっぱり予定どおり行けます", BACK_OK)
        after = await _state(sessions, uid)

    assert "承知" in _text(sent) or "かしこまり" in _text(sent), _text(sent)
    assert confirm_text.splitlines()[0] in _text(sent), "手続きの途中なのに、今の確認を出し直さなかった"
    assert after["mode"] == mode_before and after["draft"] == draft_before


@pytest.mark.asyncio
async def test_during_a_change_it_says_the_time_can_be_moved_and_asks_the_current_question_again():
    async with clinic() as (sessions, ids):
        uid, _patient_id, rid, _day_ = await _with_reservation(sessions, ids)
        before = await _get(sessions, rid)
        await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": rid})
        sent, _ = await say(sessions, uid, "電車が止まってて間に合わないかも", UNSURE)
        shown = _text(sent)
        state = await _state(sessions, uid)
        after = await _get(sessions, rid)

    assert "変更をご希望ですか" not in shown and "変更しますか" not in shown, "変更の途中なのに変更を希望するかを聞いた"
    assert "ずらす" in shown, shown
    assert state["mode"] == "autopilot_change_datetime"
    assert state["draft"].get("autopilot_change_reservation_id") == rid
    assert _same(before, after)


@pytest.mark.asyncio
async def test_without_a_reservation_but_with_a_dated_draft_it_asks_about_the_booking_in_progress():
    """予約が無く、日時の入った下書きがある：電話にせず、今取ろうとしている予約の時間を変えるかを聞く。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        other = _day(9)
        await say(sessions, uid, f"{other.month}/{other.day}の15時から予約したいです",
                  {"intent": "new", "date": other.isoformat(), "time": "15:00"})
        mid_mode = (await _state(sessions, uid))["mode"]
        mid_draft = (await _state(sessions, uid))["draft"]
        sent, _ = await say(sessions, uid, "電車が止まってて間に合わないかも", UNSURE)
        state = await _state(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert "お電話" not in _text(sent), _text(sent)
    assert "変更" in _text(sent) or "変え" in _text(sent), _text(sent)
    assert booked == []
    assert state["mode"] == mid_mode and state["draft"] == mid_draft


@pytest.mark.asyncio
async def test_a_question_asked_on_an_earlier_day_is_no_longer_waiting_for_an_answer():
    """聞き返しも「その日のうちだけ」（Q43 と同じ）。前の日の聞き返しへの「予定どおり行けます」は、ただの相づち（返信しない）。"""
    from app.services import line_state

    async with clinic() as (sessions, ids):
        uid, _patient_id, rid, _day_ = await _with_reservation(sessions, ids)
        await say(sessions, uid, "電車が止まってて間に合わないかも", UNSURE)
        async with sessions() as db:
            await line_state.set_context_value(
                db, uid, "i6_pending", {"kind": "change", "asked_at": "2020-01-01T09:00:00+09:00"}
            )
            await db.commit()
        sent, _ = await say(sessions, uid, "やっぱり予定どおり行けます", BACK_OK)
        state = await _state(sessions, uid)

    assert not sent
    assert "i6_pending" not in state["context_data"]
