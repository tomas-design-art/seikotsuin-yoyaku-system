"""LINE自動予約：料金の案内のあと・スタッフ対応の印が残っている人・内部エラーのときに、会話が行き止まりにならないことを、
本物の PostgreSQL と実際のメッセージ処理で固定する（正解 B6・A10・I3・Q27）。

決めごと：
  - 料金の質問には、ホームページの料金ページを案内する決まった文だけを返す（B6）。案内しても会話は止めない（A10・I3）
  - 確認・候補・質問・予約選びの最中なら、案内のあとに今の質問をそのまま（ボタンごと）出し直す。下書きは残す（Q27）
  - スタッフが後から返す前提の文（「担当者からご案内します」）で終わらせない。内部エラーのときは医院への電話の案内
  - スタッフが「自分で返信」を選んで止めた会話は、今までどおり自動返信を止める
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.api import line
from app.models.notification_log import NotificationLog
from app.services import confirmation, line_inbox
from app.services.clinic_context import build_price_guidance_message
from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import _buttons, _day, _patient, _set_state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_menu_real_db import _reservations
from tests.test_line_non_text_events_real_db import (
    ROUTES,
    _all,
    _asked_for_a_day,
    _choosing,
    _confirming,
    _event,
    _idle,
    _receive,
    _same_conversation,
    _saved,
    _stop_by_staff,
)

PRICE = {"intent": "question", "has_reservation_intent": False}
QUESTION = {"intent": "question", "has_reservation_intent": False}
DEAD_END = "担当者"


async def _price_text(sessions) -> str:
    async with sessions() as db:
        return await build_price_guidance_message(db)


async def _notices(sessions) -> list[str]:
    async with sessions() as db:
        return [row.message for row in (await db.execute(select(NotificationLog))).scalars()]


# ─── 何も進んでいないとき ───


@pytest.mark.asyncio
async def test_after_the_price_guidance_the_next_question_is_answered_as_usual():
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        price = await _price_text(sessions)
        sent, _ = await say(sessions, uid, "料金はいくらですか？", PRICE)
        after = await _saved(sessions, uid)
        following, _ = await say(sessions, uid, "何時までやっていますか？", QUESTION)
        notices = await _notices(sessions)

    assert [m.get("text") for m in sent] == [price], "料金は決まった文だけ"
    assert after["mode"] == "idle"
    assert following and DEAD_END not in _text(following), _text(following)
    assert len([n for n in notices if "料金" in n]) == 1, "院内の記録は残す"
    assert not [n for n in notices if "手動対応中" in n], notices


@pytest.mark.asyncio
async def test_a_booking_can_start_right_after_the_price_guidance():
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        await _setup(sessions)
        await say(sessions, uid, "料金はいくらですか？", PRICE)
        day = _day(9)
        await say(sessions, uid, f"{day.month}/{day.day}の15時から",
                  {"intent": "new", "date": day.isoformat(), "time": "15:00"})
        after = await _saved(sessions, uid)

    assert after["mode"] in line._CONFIRM_FORM_MODES.values(), after["mode"]


# ─── 手続きの最中 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["料金はいくらですか？", "マッスルセラピーはいくらですか？", "保険は使えますか？"])
async def test_a_price_question_on_a_confirmation_is_answered_and_the_confirmation_comes_back(words):
    async with clinic() as (sessions, _ids):
        uid, patient_id, asked = await _confirming(sessions)
        price = await _price_text(sessions)
        before = await _saved(sessions, uid)
        sent, _ = await say(sessions, uid, words, PRICE)
        after = await _saved(sessions, uid)
        await press(sessions, uid, sent, "はい")
        booked = await _reservations(sessions, patient_id)

    assert sent[0]["text"] == price and sent[1:] == asked[-1:], sent
    _same_conversation(before, after)
    assert [r.status for r in booked] == ["CONFIRMED"], "案内のあとの「はい」で予約できない"


@pytest.mark.asyncio
async def test_a_price_question_while_choosing_brings_the_same_candidates_back():
    async with clinic() as (sessions, _ids):
        uid, asked = await _choosing(sessions)
        before = await _saved(sessions, uid)
        sent, _ = await say(sessions, uid, "ちなみに料金はいくらですか？", PRICE)
        after = await _saved(sessions, uid)
        await press(sessions, uid, sent, _buttons(sent)[0]["label"])
        chosen = await _saved(sessions, uid)

    assert sent[1:] == asked[-1:] and _buttons(sent) == _buttons(asked)
    _same_conversation(before, after)
    assert chosen["mode"] in {"autopilot_slot_confirm", "autopilot_booking_confirm"}, chosen["mode"]


@pytest.mark.asyncio
async def test_a_price_question_while_a_question_waits_asks_the_same_question_again():
    async with clinic() as (sessions, _ids):
        uid, asked = await _asked_for_a_day(sessions)
        before = await _saved(sessions, uid)
        sent, _ = await say(sessions, uid, "その前に、料金はいくらですか？", PRICE)
        again, _ = await say(sessions, uid, "会計はカードも使えますか？", PRICE)
        after = await _saved(sessions, uid)

    assert sent[1:] == asked[-1:] == again[1:]
    _same_conversation(before, after)


@pytest.mark.asyncio
@pytest.mark.parametrize("words, parse, mode", [
    ("キャンセルしたいです", {"intent": "cancel"}, "autopilot_cancel_confirm"),
    ("予約を変更したいです", {"intent": "change"}, "autopilot_change_datetime"),
])
async def test_a_price_question_during_a_cancel_or_a_change_keeps_it_going(words, parse, mode):
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        rid = await _reserve(sessions, patient_id, ids["tokita"], _day(), "11:00", 60, menus["muscle"])
        asked, _ = await say(sessions, uid, words, parse)
        before = await _saved(sessions, uid)
        assert before["mode"] == mode
        sent, _ = await say(sessions, uid, "料金はいくらですか？", PRICE)
        after = await _saved(sessions, uid)
        kept = await _get(sessions, rid)

    assert sent[1:] == asked[-1:], sent
    _same_conversation(before, after)
    assert kept.status == "CONFIRMED"


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["料金はいくらですか？", "次の予約はいつですか？"])
async def test_a_question_misread_by_the_ai_is_never_taken_as_a_yes(words):
    """AI が質問と読まなかったときも、「〜はいくら」「〜はいつ」の並びを「はい」と読んで取消・予約を実行しない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        rid = await _reserve(sessions, patient_id, ids["tokita"], _day(), "11:00", 60, menus["muscle"])
        await say(sessions, uid, "キャンセルしたいです", {"intent": "cancel"})
        sent, _ = await say(sessions, uid, words, {"intent": "other", "has_reservation_intent": False})
        kept = await _get(sessions, rid)

    assert kept.status == "CONFIRMED", _text(sent)


@pytest.mark.parametrize("words", ["料金はいくらですか", "回数券はいくつありますか", "予約はいつですか", "お時間はいかがですか"])
def test_question_words_after_the_particle_are_not_a_yes(words):
    assert confirmation.read_answer(words) == confirmation.UNCLEAR


@pytest.mark.parametrize("words", ["はい", "はい、いつでも大丈夫です", "はいいつでも", "はい、いくらでも待ちます", "はいお願いします"])
def test_a_real_yes_is_still_a_yes(words):
    assert confirmation.read_answer(words) == confirmation.YES


@pytest.mark.asyncio
async def test_a_wish_and_the_price_in_one_message_do_not_stop_the_conversation():
    """日時の希望と料金の質問が1通に混ざった文（A63）は返し方の決めが無い。会話が止まらないことだけを固定する。"""
    async with clinic() as (sessions, _ids):
        uid, _asked = await _asked_for_a_day(sessions)
        day = _day(9)
        sent, _ = await say(sessions, uid, f"{day.month}/{day.day}の15時でお願いします。あと、料金もいくらですか？",
                            {"intent": "question", "date": day.isoformat(), "time": "15:00"})
        after = await _saved(sessions, uid)

    assert sent and DEAD_END not in _text(sent)
    assert after["mode"] in line._AUTOPILOT_BOOKING_MODES


# ─── スタッフ対応の印が残っている人（前の料金の案内などで付いたもの） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("words, parse", [
    ("何時までやっていますか？", QUESTION),
    ("駐車場はありますか？", QUESTION),
    ("わかりました", {"intent": "other", "has_reservation_intent": False}),
])
async def test_someone_left_in_the_staff_mode_is_answered_as_usual(words, parse):
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        await _set_state(sessions, uid, "manual", {"last_question_category": "price"})
        sent, _ = await say(sessions, uid, words, parse)
        after = await _saved(sessions, uid)
        notices = await _notices(sessions)

    assert DEAD_END not in _text(sent), _text(sent)
    assert after["mode"] != "manual"
    assert not [n for n in notices if "手動対応中" in n], notices


@pytest.mark.asyncio
async def test_a_picture_from_someone_left_in_the_staff_mode_is_answered():
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        await _set_state(sessions, uid, "manual", {})
        out = await _receive(sessions, [_event(uid, "image")])

    assert len(_all(out)) == 1 and DEAD_END not in _text(_all(out))


@pytest.mark.asyncio
async def test_a_conversation_the_staff_took_over_stays_with_the_staff():
    """スタッフが「自分で返信」を選んで止めた会話。止めたまま、来た文を院へ知らせる（今までと同じ）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        await _stop_by_staff(sessions, uid)
        await say(sessions, uid, "何時までやっていますか？", QUESTION)
        after = await _saved(sessions, uid)
        notices = await _notices(sessions)

    assert after["mode"] == "manual"
    assert len([n for n in notices if "手動対応中" in n]) == 1


# ─── 内部エラー ───


@pytest.mark.asyncio
async def test_when_the_answer_cannot_be_written_the_patient_is_asked_to_call():
    """質問への答えを Gemini が書けなかったとき（テストでは鍵が無いので必ずこうなる）も、スタッフ待ちの文にしない。"""
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        sent, _ = await say(sessions, uid, "営業時間を教えてください", QUESTION)

    assert "医院に直接お電話ください" in _text(sent) and DEAD_END not in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_when_the_program_fails_the_patient_is_asked_to_call(route):
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        event = _event(uid, "text", text="予約したいです")
        with patch("app.api.line.parse_line_message", new=AsyncMock(side_effect=RuntimeError("落ちた"))), \
             patch("app.api.line._get_line_display_name", new=AsyncMock(return_value=None)):
            # 受信箱を通る人には、やり直しても返せなかったときに1回だけ送る（やり直しが通れば本来の返事だけが届く）
            out = await _receive(sessions, [event], route, rounds=line_inbox.MAX_ATTEMPTS)

    replies = [text for sent in out if sent["via"] == "reply" for text in [m["text"] for m in sent["messages"]]]
    assert len(replies) == 1, out
    assert "医院に直接お電話ください" in replies[0] and DEAD_END not in replies[0], replies
