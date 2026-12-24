"""LINE自動予約：本人確認の入力の途中の「いつもの」（正解 Q42・P36・P37・オーナー 2026-12-19）と、Q42 の範囲。

決めごと：
  - 本人確認の入力（氏名・電話番号、読み仮名・生年月日）の途中の「いつもの」「前回と同じ先生」は、希望の文を覚えておき、
    入力の質問を続ける。予約は作らない。本人確認で見つかったあとに、その文を改めて受ける（見つかった人だけ）
  - 新規登録に進んだ人は、初回なのでその内容が無いことを伝えて、日時を聞く（Q33・P38 A01）。覚えた文は残さない
  - Q42（入力のやり直しの案内）は「本人確認で該当する人が見つからなかった会話」にだけ効く。
    LINE 登録済みで来院の記録も既定の設定も無い人（新規登録した直後など）の「いつもの」は、今までの動き（初回の人と同じ聞き方）
見るのは患者の登録と会話の状態・返信の文。
"""
from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import func, select

from app.models.patient import Patient
from app.services import line_state
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import _patient, _set_state, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, say

_USUAL_PARSE = {"intent": "new", "menu_hint": "usual", "constraints": ["ref_history"]}
_PHONE = "09000000123"  # 実在しない電話（見本）


async def _set_context(sessions, uid: str, key: str, value) -> None:
    async with sessions() as db:
        await line_state.set_context_value(db, uid, key, value)
        await db.commit()


async def _patient_count(sessions) -> int:
    async with sessions() as db:
        return (await db.execute(select(func.count()).select_from(Patient))).scalar_one()


async def _registered_regular(sessions, ids) -> Patient:
    """予約システムに登録済みで、いつものがある人（LINE には未連携）。"""
    menus = await _setup(sessions)
    async with sessions() as db:
        patient = Patient(
            name="見本 花子", phone=_PHONE, reading="みほん はなこ", birth_date=datetime(1990, 4, 1).date(),
            default_menu_id=menus["muscle"], default_duration=60, preferred_practitioner_id=ids["tokita"],
        )
        db.add(patient)
        await db.commit()
        return patient


# ─── Q42 の範囲 ───


@pytest.mark.asyncio
async def test_the_usual_from_a_registered_patient_without_history_is_not_sent_back_to_the_identity_entry():
    """新規登録した直後の人（LINE 登録済み・来院の記録も既定の設定も無い）の「いつもの」は、入力のやり直しにしない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        await _setup(sessions)
        sent, _ = await say(sessions, uid, "いつもので予約したいです", _USUAL_PARSE)
        state = await _state(sessions, uid)

    assert state["mode"] != "autopilot_setup_name_phone", state["mode"]
    assert "お名前" not in _text(sent) and "電話番号" not in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_the_usual_in_a_conversation_where_identity_was_not_found_goes_back_to_the_entry():
    """本人確認で見つからなかった会話（分からない返事を数えている印がある）だけが、Q42 の対象：入力のやり直しを案内する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        await _setup(sessions)
        await _set_context(sessions, uid, "identity_unclear", 1)
        sent, _ = await say(sessions, uid, "いつもので予約したいです", _USUAL_PARSE)
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_setup_name_phone", state["mode"]
    assert "電話番号" in _text(sent) and "お名前" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_the_usual_after_the_retry_in_a_not_found_conversation_guides_to_the_phone():
    """入力のやり直しのあとも見つからなかった会話（identity_retry が1）では、続けて電話を案内する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        await _setup(sessions)
        await _set_context(sessions, uid, "identity_retry", 1)
        sent, _ = await say(sessions, uid, "いつもので予約したいです", _USUAL_PARSE)

    assert "お電話" in _text(sent), _text(sent)


# ─── P36・P37：入力の途中の「いつもの」 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("wish", ["いつもので予約したいです", "前回と同じ先生でお願いします", "前回と同じ施術時間で"])
async def test_a_usual_during_the_name_and_phone_entry_is_remembered_and_the_question_continues(wish):
    async with clinic() as (sessions, ids):
        uid = "U-setup-wish"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        before = await _patient_count(sessions)
        sent, _ = await say(sessions, uid, wish, {"intent": "new"})
        state = await _state(sessions, uid)
        after = await _patient_count(sessions)

    assert state["mode"] == "autopilot_setup_name_phone", state["mode"]
    assert after == before, "本人確認の前に患者を作った"
    assert "電話番号" in _text(sent), _text(sent)  # 入力の質問を続ける（名前は LINE のプロフィールから補われる）
    assert "承り" in _text(sent), "希望を受け取った旨が無い: " + _text(sent)
    assert state["context_data"].get("setup_wish_text") == wish


@pytest.mark.asyncio
async def test_a_usual_during_the_reading_and_birth_entry_is_remembered_and_the_question_continues():
    async with clinic() as (sessions, ids):
        uid = "U-setup-wish-2"
        await _set_state(sessions, uid, "autopilot_setup_reading_birth", {"setup_name": "見本 太郎", "setup_phone": "09011112222"})
        sent, _ = await say(sessions, uid, "いつもの先生でお願いします", {"intent": "new"})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_setup_reading_birth", state["mode"]
    assert "読み仮名" in _text(sent) and "生年月日" in _text(sent), _text(sent)
    assert "承り" in _text(sent)
    assert state["draft"].get("setup_name") == "見本 太郎", "入力できた分を捨てた"


@pytest.mark.asyncio
async def test_the_remembered_usual_is_taken_after_identity_is_found():
    """見つかった人には、連携の完了の一言のあとに、いつもの で日時を聞く（予約はまだ作らない）。"""
    async with clinic() as (sessions, ids):
        await _registered_regular(sessions, ids)
        uid = "U-setup-wish-3"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        await say(sessions, uid, "いつもので予約したいです", {"intent": "new"})
        sent, _ = await say(
            sessions, uid, f"見本 花子 {_PHONE}", {**_USUAL_PARSE, "has_reservation_intent": True}
        )
        state = await _state(sessions, uid)

    assert "LINE連携が完了" in _text(sent), _text(sent)
    assert state["draft"].get("menu_name") == "マッスルセラピー" and state["draft"].get("usual_confirmed") is True, state["draft"]
    assert state["mode"] == "waiting_datetime", state["mode"]  # いつもの で日時を聞く（予約はまだ作らない）
    assert "setup_wish_text" not in state["context_data"], "反映したあとも希望の文が残っている"


@pytest.mark.asyncio
async def test_without_a_remembered_wish_the_completion_message_is_unchanged():
    async with clinic() as (sessions, ids):
        await _registered_regular(sessions, ids)
        uid = "U-setup-wish-4"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        sent, _ = await say(sessions, uid, f"見本 花子 {_PHONE}", {"intent": "other"})
        state = await _state(sessions, uid)

    assert _text(sent).startswith("LINE連携が完了しました"), _text(sent)
    assert state["mode"] == "idle"


@pytest.mark.asyncio
async def test_a_person_who_registers_as_new_is_told_there_is_no_usual_yet_and_asked_for_the_date():
    """新規登録に進んだ人の「いつもの」は、内容が無いことを伝えて日時を聞く。

    以前は「扱いが決まっていない」として何も言わないことを固定していた。Q33 で決まったので書き直した。
    """
    async with clinic() as (sessions, ids):
        uid = "U-setup-wish-5"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        await say(sessions, uid, "いつもので予約したいです", {"intent": "new"})
        await _set_state(sessions, uid, "autopilot_setup_confirm_new", {"setup_name": "見本 新子", "setup_phone": "09022223333"})
        sent, _ = await say(sessions, uid, "はい", {"intent": "other"})
        state = await _state(sessions, uid)

    assert _text(sent).startswith("LINE連携が完了しました"), _text(sent)
    assert "「いつもの」の内容の登録はございません" in _text(sent), _text(sent)
    assert "ご希望日" in _text(sent) and "お時間" in _text(sent), _text(sent)
    assert "setup_wish_text" not in state["context_data"]


@pytest.mark.asyncio
async def test_the_remembered_wish_is_dropped_when_the_flow_ends_with_the_phone_guidance():
    async with clinic() as (sessions, ids):
        uid = "U-setup-wish-6"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        await say(sessions, uid, "いつもので予約したいです", {"intent": "new"})
        await _set_state(sessions, uid, "autopilot_setup_confirm_new", dict(setup_name="見本 太郎", setup_phone="09044445555"))
        await _set_context(sessions, uid, "identity_retry", 1)
        sent, _ = await say(sessions, uid, "いいえ", {"intent": "other"})  # 2回目の見つからない＝電話の案内
        state = await _state(sessions, uid)

    assert "お電話" in _text(sent), _text(sent)
    assert "setup_wish_text" not in state["context_data"]
