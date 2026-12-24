"""LINE自動予約：入口の直しの点検（Q41 の言い方の境目・本人確認のあとに反映する希望の文の扱い）。

決めごと：
  - 「30分後ろにずらしたい」の「ずらす」は開始をずらす（A19）そのものの言葉。予約がある人でも、新しい予約の下書きに
    元の時刻があれば新しい予約の言い直し（予約が無い人と同じ動き）
  - 「変更」の語があって予約がある人の「30分遅らせて変更したい」は、すでにある予約の開始をずらす話。30分を施術時間と読まず、
    確認（元の日時つき）を出す。すでにある予約は「はい」まで動かさない
  - 本人確認の入力の途中で言われた「いつもの」は、その日のうちだけ反映する。電話番号などの数字の並びは覚えない。
    改めて受けた文に返信が無いときも、連携の完了の返信は必ず送る
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.api import line as line_module
from tests.test_line_change_buttons_real_db import _get
from tests.test_line_change_cancel_real_db import _patient, _set_state, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, say
from tests.test_line_identity_wish_real_db import _PHONE, _registered_regular, _set_context
from tests.test_line_menu_real_db import _reservations
from tests.test_line_relative_restatement_real_db import _CHANGE, _existing_and_new_booking


@pytest.mark.asyncio
@pytest.mark.parametrize("with_existing", [True, False])
async def test_shifting_with_the_verb_zurasu_is_a_new_booking_restatement_with_or_without_a_reservation(with_existing):
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, _new_day = await _existing_and_new_booking(sessions, ids, with_existing=with_existing)
        before = await _get(sessions, rid) if rid else None
        sent, _ = await say(sessions, uid, "30分後ろにずらしたい", _CHANGE)
        state = await _state(sessions, uid)
        after = await _get(sessions, rid) if rid else None

    assert state["draft"]["time"] == "15:30" and state["draft"]["duration_minutes"] == 60, state["draft"]
    assert state["mode"] == "autopilot_booking_confirm", state["mode"]
    assert "15:30" in _text(sent), _text(sent)
    if rid:
        assert (before.start_time, before.end_time) == (after.start_time, after.end_time)


@pytest.mark.asyncio
@pytest.mark.parametrize("text, shifted", [("30分遅らせて変更したい", "11:30"), ("予約を30分早めに変更したい", "10:30")])
async def test_shifting_with_a_change_word_for_a_person_with_a_reservation_is_about_the_existing_reservation(text, shifted):
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, _new_day = await _existing_and_new_booking(sessions, ids, with_existing=True)
        before = await _get(sessions, rid)
        sent, _ = await say(sessions, uid, text, _CHANGE)
        state = await _state(sessions, uid)
        after = await _get(sessions, rid)
        booked = await _reservations(sessions, patient_id)

    assert (before.start_time, before.end_time) == (after.start_time, after.end_time), "確認の前に予約が動いた"
    assert len(booked) == 1
    assert state["mode"] == "autopilot_change_confirm", state["mode"]
    assert state["draft"].get("duration_minutes") == 60, "ずらす30分を施術時間と読んだ: %s" % state["draft"]
    assert shifted in _text(sent) and "11:00" in _text(sent), _text(sent)  # 元の日時と、ずらした時刻


# ─── 本人確認のあとに反映する希望の文 ───


@pytest.mark.asyncio
async def test_the_remembered_wish_does_not_keep_a_phone_number_typed_in_the_same_message():
    async with clinic() as (sessions, ids):
        uid = "U-verify-wish-1"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        await say(sessions, uid, "見本 花子 09012345678 いつもので予約したいです", {"intent": "new"})
        state = await _state(sessions, uid)

    remembered = state["context_data"].get("setup_wish_text") or ""
    assert "いつもの" in remembered
    assert "0901234" not in remembered, remembered


@pytest.mark.asyncio
async def test_a_wish_remembered_on_an_earlier_day_is_not_taken_after_identity_is_found():
    async with clinic() as (sessions, ids):
        await _registered_regular(sessions, ids)
        uid = "U-verify-wish-2"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        await say(sessions, uid, "いつもので予約したいです", {"intent": "new"})
        await _set_context(sessions, uid, "setup_wish_on", "2026-01-01")  # 前の日に覚えた希望
        sent, _ = await say(sessions, uid, f"見本 花子 {_PHONE}", {"intent": "other"})
        state = await _state(sessions, uid)

    assert _text(sent).startswith("LINE連携が完了しました"), _text(sent)
    assert "いつもの" not in _text(sent)
    assert state["mode"] == "idle", state["mode"]
    assert "setup_wish_text" not in state["context_data"]


@pytest.mark.asyncio
async def test_the_completion_message_is_still_sent_when_the_replayed_wish_gets_no_reply():
    async with clinic() as (sessions, ids):
        await _registered_regular(sessions, ids)
        uid = "U-verify-wish-3"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        await say(sessions, uid, "いつもので予約したいです", {"intent": "new"})
        original = line_module._handle_text_message

        async def silent_for_the_replay(event, db):
            if event["message"]["text"] == "いつもので予約したいです":
                return None  # 改めて受けた文には返信しない
            return await original(event, db)

        with patch.object(line_module, "_handle_text_message", new=silent_for_the_replay):
            sent, _ = await say(sessions, uid, f"見本 花子 {_PHONE}", {"intent": "other"})

    assert "LINE連携が完了しました" in _text(sent), _text(sent)
