"""LINE自動予約：本人確認で該当する人が見つからなかった人（正解 Q42・オーナー 2026-12-19）。

決めごと：
  - 新規登録の確認に「いいえ」と答えた・「いつもの」「前回と同じ先生」と言った人は、新規登録には進めない。
    氏名・電話番号の入力のやり直しを案内する。それでも見つからなければ医院への電話を案内する
  - 意味の分からない文：1回目は同じ確認をそのまま出し直す・2回目は最初からやり直しの案内（氏名・電話番号の入力から）・
    3回目は丁寧なお詫びと医院への電話の案内（I1〜I2 と同じ数え方）
  - 「いつもの」と言ったのに前回の内容が無い人も、いつもの・前回の内容を作り出さない。入力のやり直しの案内にするのは、
    本人確認で見つからなかった会話（identity_retry・identity_unclear の印がある）だけ。新規登録した直後の人は今までどおり
見るのは患者の登録と会話の状態。新規登録で患者を作らないこと。
"""
from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.models.patient import Patient
from app.services import line_state
from tests.test_line_change_cancel_real_db import _patient, _set_state, _state, clinic
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_confirm_and_buttons_real_db import _text, say

# 実在しない氏名・電話（見本）
_INPUT = {"setup_name": "見本 花子", "setup_phone": "09000000000"}


async def _only_setup_user(sessions, mode: str = "autopilot_setup_confirm_new", draft: dict | None = None) -> str:
    uid = "U-identity-test"
    await _set_state(sessions, uid, mode, draft if draft is not None else dict(_INPUT))
    return uid


async def _count_patients(sessions) -> int:
    async with sessions() as db:
        return (await db.execute(select(func.count()).select_from(Patient))).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["いいえ", "いや違います", "いつもの予約でお願いします", "前回と同じ先生でお願いします", "前回と同じ施術時間で"])
async def test_a_no_to_the_new_registration_goes_back_to_the_name_and_phone_entry(answer):
    async with clinic() as (sessions, ids):
        uid = await _only_setup_user(sessions)
        before = await _count_patients(sessions)
        sent, _ = await say(sessions, uid, answer, {"intent": "other"})
        state = await _state(sessions, uid)
        after = await _count_patients(sessions)

    assert after == before, "新規登録に進んで患者を作った"
    assert state["mode"] == "autopilot_setup_name_phone", state["mode"]
    assert "お電話" not in _text(sent)
    assert "電話番号" in _text(sent) and "お名前" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_not_found_again_after_the_retry_guides_to_the_phone():
    async with clinic() as (sessions, ids):
        uid = await _only_setup_user(sessions)
        await say(sessions, uid, "いいえ", {"intent": "other"})          # 1回目：入力のやり直し
        await _set_state(sessions, uid, "autopilot_setup_confirm_new", dict(_INPUT))  # 入力しなおしても見つからなかった
        before = await _count_patients(sessions)
        sent, _ = await say(sessions, uid, "いいえ", {"intent": "other"})  # もう一度
        state = await _state(sessions, uid)
        after = await _count_patients(sessions)

    assert "お電話" in _text(sent), _text(sent)
    assert after == before
    assert state["mode"] not in {"autopilot_setup_confirm_new", "autopilot_setup_name_phone"}


@pytest.mark.asyncio
async def test_unclear_answers_on_the_confirmation_are_counted_1_2_3():
    async with clinic() as (sessions, ids):
        uid = await _only_setup_user(sessions)
        first, _ = await say(sessions, uid, "うーん", {"intent": "other"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_setup_confirm_new"
        assert "お電話" not in _text(first) and "新規登録として進める場合" in _text(first), _text(first)

        second, _ = await say(sessions, uid, "ちょっと", {"intent": "other"})
        mid = await _state(sessions, uid)
        assert mid["mode"] == "autopilot_setup_name_phone", mid["mode"]
        assert "お電話" not in _text(second)

        await _set_state(sessions, uid, "autopilot_setup_confirm_new", dict(_INPUT))
        # 3回目：数えている途中なので、確認の最初の聞き直しから数え直さない（1回目・2回目が済んでいる）
        third, _ = await say(sessions, uid, "なるほど", {"intent": "other"})
        fourth, _ = await say(sessions, uid, "へえ", {"intent": "other"})

    assert "お電話" in _text(third) or "お電話" in _text(fourth), _text(third) + _text(fourth)


@pytest.mark.asyncio
async def test_a_patient_without_history_who_asks_for_the_usual_is_not_given_a_made_up_usual():
    """来院の記録が無いのに「いつもの」と言った人は、いつもの を作り出されない（初回の人と同じ聞き方）。
    本人確認で見つからなかった会話の印があるときだけ、入力のやり直しの案内（印が無い人は test_line_identity_wish_real_db.py）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        async with sessions() as db:
            await line_state.set_context_value(db, uid, "identity_unclear", 1)
            await db.commit()
        sent, _ = await say(sessions, uid, "いつもので予約したいです",
                            {"intent": "new", "menu_hint": "usual", "constraints": ["ref_history"]})
        state = await _state(sessions, uid)

    assert state["draft"].get("usual_confirmed") is not True, state["draft"]
    assert "電話番号" in _text(sent) and "お名前" in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_setup_name_phone", state["mode"]
