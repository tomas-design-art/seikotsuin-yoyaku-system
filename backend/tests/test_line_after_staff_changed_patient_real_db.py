"""LINE の取消・変更の確認を出したあとに、スタッフがその予約を別の患者さんに付け替えた（予約詳細の［編集］）とき。

その予約はもう、LINE の相手の予約ではない。「はい」と答えられても、ほかの患者さんの予約を取り消さない・動かさない
（Claude Code が決めたこと。予約ボードの今の事実に合わせる＝正解 B1）。

見るのは、予約表と患者さんに届いた文。本物の PostgreSQL と、本番と同じ受信箱を通す。
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.api import line
from tests.test_line_change_cancel_real_db import _book, _day, _patient, _reservation, _state, clinic
from tests.test_line_robust_real_db import Inbox, _ask_both, _ask_cancel, _ask_change, _data, _joined
from tests.test_line_r5_misc_real_db import _YES, _ready, _reserve, _waiting_for_yes, tap
from tests.test_reservation_line_notice_real_db import _call, staff_moves
from tests.test_same_slot_at_once_real_db import _another_patient

CANCELLED, CHANGED = "キャンセルしました", "変更しました"


async def _hand_over(sessions, reservation_id: int) -> int:
    """スタッフが予約詳細の［編集］で、患者さんを別の人にして保存する。"""
    other = await _another_patient(sessions)
    saved = await _call(sessions, "PUT", f"/api/reservations/{reservation_id}", {"patient_id": other})
    assert saved.status_code == 200, saved.text
    return other


async def _facts(sessions, reservation_id: int) -> tuple:
    r = await _reservation(sessions, reservation_id)
    return r.patient_id, r.status, r.start_time, r.end_time, r.practitioner_id, r.menu_id, r.notes


async def _answer(box: Inbox, uid: str, asked: list[dict], how: str) -> str:
    sent = await (box.tap(uid, _data(asked, "はい")) if how == "button" else box.say(uid, how))
    return _joined(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["button", "はい", "えっと"])
@pytest.mark.parametrize("flow", ["cancel", "change"])
async def test_a_booking_handed_to_another_patient_is_left_alone(flow, how):
    """確認のあとで別の患者さんの予約になっていたら、何と答えられても触らない。その予約の日時も出し直さない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        asked = await (_ask_cancel(box, uid) if flow == "cancel" else _ask_change(box, uid, own, day, "16:00"))
        other = await _hand_over(sessions, own)
        before = await _facts(sessions, own)
        told = await _answer(box, uid, asked, how)
        after = await _facts(sessions, own)
        mode = (await _state(sessions, uid))["mode"]

    assert after == before and after[0] == other
    assert CANCELLED not in told and CHANGED not in told, told
    assert "お電話" in told and "よろしいでしょうか" not in told, told
    assert mode == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["cancel", "both", "change", "menu"])
async def test_handing_over_while_the_yes_is_handled_leaves_the_booking_alone(flow):
    """「はい」を処理している最中（予約を書く直前）に付け替えられても、同じ。残りのご自身の予約も、確認し直すまで触らない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "13:00", 60, menus["muscle"], menus["self_pay_color"])
        rest = await _book(sessions, patient_id, ids["tokita"], _day(12), "15:00") if flow == "both" else None
        box = Inbox(sessions)
        if flow in ("cancel", "both"):
            asked = await (_ask_cancel if flow == "cancel" else _ask_both)(box, uid)
        elif flow == "change":
            asked = await _ask_change(box, uid, own, day, "16:00")
        else:
            await _waiting_for_yes(
                sessions, uid, own, ids["tokita"], day, "13:00", 60,
                autopilot_change_menu_kind="insurance",
                autopilot_change_menu_id=menus["extension"],
                autopilot_change_menu_name="保険延長",
            )
            asked = []
        check, seen = line.ensure_not_stopped, []

        async def staff_is_faster(db, line_user_id):
            if not seen:
                await _hand_over(sessions, own)
                seen.append(await _facts(sessions, own))
            await check(db, line_user_id)

        with patch("app.api.line.ensure_not_stopped", new=staff_is_faster):
            sent = await (box.tap(uid, _data(asked, "はい")) if asked else tap(sessions, uid, _YES))
        told, after = _joined(sent), await _facts(sessions, own)
        left = await _reservation(sessions, rest) if rest else None

    assert seen and after == seen[0]
    assert CANCELLED not in told and CHANGED not in told and "お電話" in told, told
    if flow == "both":
        assert left.status == "CONFIRMED" and "15:00" in told and "キャンセルしてよろしいですか" in told, told


@pytest.mark.asyncio
async def test_cancelling_both_cancels_only_the_ones_still_own():
    """「両方」の確認のあとで1件が別の患者さんの予約になった：残りの自分の予約だけを、確認し直してから取り消す。
    付け替えた予約の今の日時は伝えない。"""
    async with clinic() as (sessions, ids):
        first_day, second_day = sorted((_day(9), _day(12)))
        uid, patient_id = await _patient(sessions)
        handed = await _book(sessions, patient_id, ids["tokita"], first_day, "13:00")
        own = await _book(sessions, patient_id, ids["tokita"], second_day, "15:00")
        box = Inbox(sessions)
        asked = await _ask_both(box, uid)
        await _hand_over(sessions, handed)
        await staff_moves(sessions, handed, first_day, "17:30")
        sent = await box.tap(uid, _data(asked, "はい"))
        first = _joined(sent)
        between = [(await _reservation(sessions, r)).status for r in (handed, own)]
        second = await _answer(box, uid, sent, "button")
        after = [(await _reservation(sessions, r)).status for r in (handed, own)]

    assert between == ["CONFIRMED", "CONFIRMED"] and CANCELLED not in first, first
    assert "15:00" in first and "17:30" not in first and "お電話" in first, first
    assert after == ["CONFIRMED", "CANCELLED"] and CANCELLED in second, second


@pytest.mark.asyncio
async def test_no_to_the_cancel_question_still_ends_the_procedure():
    """付け替えのあとの「いいえ」は、今までどおり、何も取り消さずに終わる。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        box = Inbox(sessions)
        asked = await _ask_cancel(box, uid)
        await _hand_over(sessions, own)
        told = _joined(await box.tap(uid, _data(asked, "いいえ")))
        status = (await _reservation(sessions, own)).status
        mode = (await _state(sessions, uid))["mode"]

    assert status == "CONFIRMED" and mode == "idle"
    assert CANCELLED not in told and "お電話" not in told, told
