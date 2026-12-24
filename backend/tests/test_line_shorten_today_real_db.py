"""D17 の追加の確かめ：今日の予約と、確認の途中の質問読み（正解 D17・D18・CD42・CD46）。

- 今日の15時から60分が取れなかったあと、短くしたいと言われたら、今日のうちだけを探す。明日以降は、患者さんが別の日を
  言うまで案内しない。
- 確認の途中の「30分でもだめですか？」を AI が質問と読んでも、担当者への引き継ぎ・やり直しの案内にせず、言い直しとして受ける。
"""
from __future__ import annotations

import pytest

from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_shorten_real_db import (
    TODAY,
    TOMORROW,
    _block,
    _new,
    _now,
    _say_at,
    _start,
    _state,
    clinic,
)

_QUESTION = {"intent": "question", "has_reservation_intent": False, "duration_minutes": 30}
_FLEX = {"intent": "question", "has_reservation_intent": False, "constraints": ["duration_flexible"]}
_NOT_NEXT_DAY = ("12/23", "明日")


async def _today_offered_from_evening(sessions, ids, uid):
    """今日15時から60分。時田は15:00〜18:00 が埋まり、上田は終日埋まっている。夕方の枠を案内される（候補の状態）。"""
    await _block(sessions, ids["tokita"], TODAY, "15:00", "18:00")
    await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
    sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _new("15:00"))
    return sent


@pytest.mark.asyncio
async def test_today_after_a_refusal_a_shorter_length_is_searched_today_from_the_requested_time():
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        first = await _today_offered_from_evening(sessions, ids, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", _QUESTION)
    assert "18:00" in _text(first)
    text = _text(sent)
    assert "18:00" in text and "30分" in text, text
    assert not any(word in text for word in _NOT_NEXT_DAY), "今日のうち。明日以降は日を言われるまで案内しない"


@pytest.mark.asyncio
@pytest.mark.parametrize("said, parse", [("30分でもだめですか？", _QUESTION), ("短い時間でもいいのでできませんか？", _FLEX)])
async def test_today_when_nothing_is_left_today_it_does_not_offer_tomorrow(said, parse):
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _today_offered_from_evening(sessions, ids, uid)
        await _block(sessions, ids["tokita"], TODAY, "10:30", "15:00")
        await _block(sessions, ids["tokita"], TODAY, "18:00", "21:00")  # 案内したあとに、ほかの時間も埋まった
        sent, _ = await _say_at(sessions, uid, _now(10, 16), said, parse)
        state = await _state(sessions, uid)
    text = _text(sent)
    assert "何日" in text, text
    assert not any(word in text for word in _NOT_NEXT_DAY), text
    assert state["mode"] == "waiting_datetime"


@pytest.mark.asyncio
async def test_a_minutes_question_during_the_booking_confirmation_is_a_restatement_not_a_handoff():
    """確認の途中で「30分でもだめですか？」（AI が質問と読む）。「理解できなかった場合…」でも、担当者への引き継ぎでもなく、
    同じ開始で30分の確認を出し直す。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], TOMORROW, "15:00", "18:00")
        await _say_at(sessions, uid, _now(10, 15), "15時から60分でお願いします", _new("15:00", day=TOMORROW))
        before = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", _QUESTION)
        state = await _state(sessions, uid)
    assert before["mode"] == "autopilot_booking_confirm"
    text = _text(sent)
    assert "理解できなかった" not in text and "電話" not in text, text
    assert state["mode"] == "autopilot_booking_confirm" and "15:00" in text and "15:30" in text, text
    assert state["draft"]["duration_minutes"] == 30


@pytest.mark.asyncio
async def test_a_minutes_word_in_a_lateness_question_is_not_a_restated_length():
    """確認の途中の「30分ほど遅れても大丈夫ですか？」の「30分」は、施術時間の言い直しではない（60分のまま）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _say_at(sessions, uid, _now(10, 15), "15時から60分でお願いします", _new("15:00", day=TOMORROW))
        await _say_at(sessions, uid, _now(10, 16), "30分ほど遅れても大丈夫ですか？", _QUESTION)
        state = await _state(sessions, uid)
    assert state["draft"]["duration_minutes"] == 60
