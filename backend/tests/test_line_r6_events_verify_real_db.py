"""LINE自動予約：料金の案内・文字でない受信・確認への返事の、となりの場面を本物の PostgreSQL で固定する。

決めごと：
  - 確認（予約・取消・変更）の最中の質問は「はい」ではない。何も実行せず、同じ確認を出し直す（原則2・原則4・I5）。
    返事の「はい」は、これまでどおり受ける
  - 料金の質問は意味の分かる返事なので、分からない返事の回数は 0 に戻る（Q30）
  - 「キャンセル料」は料金の質問で、キャンセルの依頼ではない（B6・Q27・G1）
  - 出し直す確認は、いまの下書きと同じ内容のもの。返信が届かなかったあとも、前の日時の確認を出し直さない（Q27・D13）
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from app.agents.line_parser import _rule_based_parse
from app.api import line
from app.services import confirmation
from app.services.open_price import CANCEL_FEE_GUIDANCE
from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import _buttons, _day, _patient, clinic
from tests.test_line_confirm_and_buttons_real_db import _BASE_PARSE, _text, press, say
from tests.test_line_menu_real_db import _reservations
from tests.test_line_non_text_events_real_db import (  # noqa: F401
    _all,
    _confirming,
    _event,
    _forget_recent_messages,
    _receive,
    _saved,
)

# AI の読み取り：質問・肯定でも否定でもない
QUESTION = {"intent": "question", "polarity": "none", "has_reservation_intent": False}
OTHER = {"intent": "other", "polarity": "none", "has_reservation_intent": False}
PRICE = "料金はいくらですか"
PRICE_PAGE = "メニュー・料金"

# 助詞の「は」と次の語の頭が並んで「はい」に見えるだけの質問
LOOKS_LIKE_HAI = [
    "保険証はいりますか",
    "駐車場はいっぱいですか",
    "先生はいますか",
    "何分前にはいればいいですか",
    "明日はいけますか",
    "領収書はいただけますか",
    "予約ははいってますか",
    "お風呂にはいってもいいですか",
]
# 「いい」「大丈夫」を聞いているだけの質問
ASKS_IF_IT_IS_FINE = [
    "子どもを連れて行ってもいいですか",
    "少し遅れても大丈夫ですか？",
    "ジーンズでもいいですかね",
    "着替えなくても大丈夫かな",
    "子連れでもOKですか",
    "ええと、駐車場ありますか",
]


# ─── 言葉の読み取り ───


@pytest.mark.parametrize("parsed", [QUESTION, OTHER, None])
@pytest.mark.parametrize("words", [*LOOKS_LIKE_HAI, *ASKS_IF_IT_IS_FINE])
def test_a_question_is_not_read_as_yes(words, parsed):
    assert confirmation.read_answer(words, parsed) == confirmation.UNCLEAR


@pytest.mark.parametrize("words", ["それで何分くらいかかりますか", "駐車場の場所を教えてください。よろしくお願いします"])
def test_a_sentence_read_as_a_question_is_not_a_yes_by_a_word_in_it(words):
    """AI が質問と読み、肯定とは読んでいない文は、返事の「はい」が無ければ実行しない（分からないときは実行しない側）。"""
    assert confirmation.read_answer(words, QUESTION) == confirmation.UNCLEAR


@pytest.mark.parametrize("words", [w for w in LOOKS_LIKE_HAI if w != "何分前にはいればいいですか"])
def test_the_reader_without_the_ai_does_not_read_a_question_as_yes(words):
    """AI が使えないときの読み取りでも同じ。"""
    parsed = _rule_based_parse(words)
    assert parsed["polarity"] != "affirmative"
    assert confirmation.read_answer(words, parsed) != confirmation.YES


@pytest.mark.parametrize("parsed", [QUESTION, OTHER, None])
@pytest.mark.parametrize("words", [
    "はい", "はい！", "はい。", "はい😊", "はいっ", "はいっ！お願いします", "はいですー", "はーい、はい", "はいはい", "はい いいです",
    "はい、いつでも", "はいいつでも", "はいお願いします", "はいOK", "はい、駐車場はありますか？", "それではい", "じゃあはい", "あ、はい",
    "えっと、はい", "ありがとうございます\nはい", "うん", "うん、それでいいよ", "お願いします", "お願いします。駐車場はありますか？",
    "それでお願いします", "それでいいです", "OKです", "いいですよ",
])
def test_a_real_yes_is_read_as_yes(words, parsed):
    assert confirmation.read_answer(words, parsed) == confirmation.YES


@pytest.mark.parametrize("parsed", [QUESTION, OTHER, None])
@pytest.mark.parametrize("words", ["大丈夫です", "大丈夫ですから", "了解です"])
def test_words_that_do_not_decide_are_not_read_as_yes(words, parsed):
    """これだけでは はい とも いいえ とも決まらない（正解 Q34・Q36・A37・A55）。同じ確認をもう一度出す。"""
    assert confirmation.read_answer(words, parsed) == confirmation.UNCLEAR


# ─── 確認の最中の質問では、予約表が動かない ───
# 変更の確認は「予約の施術時間を◯分に」で開く（「予約」と言わない分数だけの文は、先に2択で聞く。正解 Q21・IN15・A18）


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [*LOOKS_LIKE_HAI[:4], *ASKS_IF_IT_IS_FINE[:2]])
async def test_a_question_at_the_booking_confirmation_books_nothing(words):
    async with clinic() as (sessions, _ids):
        uid, patient_id, asked = await _confirming(sessions)
        before = await _saved(sessions, uid)
        sent, _ = await say(sessions, uid, words, QUESTION)
        after = await _saved(sessions, uid)
        booked = await _reservations(sessions, patient_id)

        assert booked == [], _text(sent)
        assert after["mode"] == before["mode"]
        assert [b.get("label") for b in _buttons(sent)] == ["はい", "いいえ"], sent
        # 出し直した確認の［はい］で、見せた日時のまま予約できる
        await press(sessions, uid, sent, "はい")
        booked = await _reservations(sessions, patient_id)
    assert [r.status for r in booked] == ["CONFIRMED"]


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [*LOOKS_LIKE_HAI[:4], ASKS_IF_IT_IS_FINE[0]])
@pytest.mark.parametrize("kind", ["cancel", "change"])
async def test_a_question_at_the_cancel_or_change_confirmation_moves_nothing(kind, words):
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        rid = await _reserve(sessions, patient_id, ids["tokita"], _day(), "16:30", 60, menus["muscle"], menus["self_pay_color"])
        before = await _get(sessions, rid)
        if kind == "cancel":
            asked, _ = await say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        else:
            asked, _ = await say(sessions, uid, "予約の施術時間を30分にしてもらえますか", {"intent": "change", "duration_minutes": 30})
        assert [b.get("label") for b in _buttons(asked)] == ["はい", "いいえ"], asked
        sent, _ = await say(sessions, uid, words, QUESTION)
        after = await _get(sessions, rid)

    assert after.status == "CONFIRMED", _text(sent)
    assert (after.start_time, after.end_time) == (before.start_time, before.end_time), _text(sent)
    assert [b.get("label") for b in _buttons(sent)] == ["はい", "いいえ"], sent


# ─── 料金の質問のあとの、分からない返事の数え方（Q30） ───


@pytest.mark.asyncio
async def test_the_price_question_starts_the_count_of_unclear_answers_again():
    async with clinic() as (sessions, _ids):
        uid, _patient_id, _asked = await _confirming(sessions)
        await say(sessions, uid, "うーん", OTHER)
        await say(sessions, uid, PRICE, QUESTION)
        sent, _ = await say(sessions, uid, "うーん", OTHER)
        after = await _saved(sessions, uid)

        assert "最初からやり直して" not in _text(sent), "料金の質問をはさんだのに、2回目と数えた"
        assert [b.get("label") for b in _buttons(sent)] == ["はい", "いいえ"], sent
        assert after["mode"] in line._CONFIRM_FORM_MODES.values()
        # 続けて分からない返事なら、2回目の案内になる
        sent, _ = await say(sessions, uid, "うーん", OTHER)
    assert "最初からやり直して" in _text(sent)


# ─── 「キャンセル料」は質問で、取消の依頼ではない。答えは作らず、医院への電話を案内する（正解 CD112） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["キャンセル料はいくらですか", "キャンセル料金はかかりますか"])
@pytest.mark.parametrize("kind", ["booking", "cancel", "change", "idle"])
async def test_asking_about_the_cancellation_fee_is_not_a_cancellation(kind, words):
    async with clinic() as (sessions, ids):
        if kind == "booking":
            uid, patient_id, asked = await _confirming(sessions)
        else:
            uid, patient_id = await _patient(sessions)
            menus = await _setup(sessions)
            await _reserve(sessions, patient_id, ids["tokita"], _day(), "16:30", 60, menus["muscle"], menus["self_pay_color"])
            asked = []
            if kind == "cancel":
                asked, _ = await say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
            elif kind == "change":
                asked, _ = await say(sessions, uid, "予約の施術時間を30分にしてもらえますか", {"intent": "change", "duration_minutes": 30})
        before, booked = await _saved(sessions, uid), await _reservations(sessions, patient_id)
        sent, _ = await say(sessions, uid, words, QUESTION)
        after, still = await _saved(sessions, uid), await _reservations(sessions, patient_id)

    assert CANCEL_FEE_GUIDANCE in _text(sent) and PRICE_PAGE not in _text(sent), sent
    assert sent[1:] == asked[-1:], "今の確認をそのまま出し直していない"
    if before:
        assert (after["mode"], after["draft"]) == (before["mode"], before["draft"])
    else:
        assert after["mode"] == "idle"
    assert [(r.status, r.start_time, r.end_time) for r in still] == [(r.status, r.start_time, r.end_time) for r in booked]


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["キャンセル料がかからないならキャンセルしたいです", "予約の取消をお願いします"])
async def test_a_real_cancellation_request_is_still_received(words):
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        await _reserve(sessions, patient_id, ids["tokita"], _day(), "16:30", 60, menus["muscle"], menus["self_pay_color"])
        await say(sessions, uid, "予約の施術時間を30分にしてもらえますか", {"intent": "change", "duration_minutes": 30})
        await say(sessions, uid, words, OTHER)
        after = await _saved(sessions, uid)
    assert after["mode"] == "autopilot_cancel_confirm"


# ─── 返信が届かなかったあとの出し直し ───


async def _say_but_the_reply_does_not_arrive(sessions, uid: str, text: str, parse: dict) -> None:
    async def refused(_client, _url, **_kwargs):
        return type("Response", (), {"status_code": 429, "text": "{}", "json": lambda self: {}})()

    with ExitStack() as stack:
        stack.enter_context(patch("app.api.line.settings.line_autopilot_enabled", True))
        stack.enter_context(patch("app.services.line_reply.settings.line_channel_access_token", "test-token"))
        stack.enter_context(patch("app.services.line_reply.httpx.AsyncClient.post", new=refused))
        stack.enter_context(patch("app.api.line._get_line_display_name", new=AsyncMock(return_value="見本")))
        stack.enter_context(patch("app.api.line.parse_line_message", new=AsyncMock(return_value={**_BASE_PARSE, **parse})))
        stack.enter_context(patch("app.api.line.merge_debounced_message", new=lambda _uid, message, *_rest: message))
        async with sessions() as db:
            await line._dispatch_line_event({
                "type": "message",
                "webhookEventId": f"ev-{uuid4().hex}",
                "replyToken": "reply-token",
                "source": {"userId": uid},
                "message": {"type": "text", "text": text},
            }, db)
            await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("next_message", ["sticker", "image", PRICE])
async def test_the_confirmation_asked_again_after_a_lost_reply_is_the_current_one(next_message):
    """15:00 の確認 → 16:00 に言い直した返事が届かなかった → 次に出し直す確認は 16:00 のもの。"""
    async with clinic() as (sessions, _ids):
        uid, patient_id, asked = await _confirming(sessions)
        assert "15:00" in _text(asked)
        await _say_but_the_reply_does_not_arrive(sessions, uid, "やっぱり16時でお願いします", {"intent": "new", "time": "16:00"})
        assert (await _saved(sessions, uid))["draft"].get("time") == "16:00"
        if next_message == PRICE:
            sent, _ = await say(sessions, uid, PRICE, QUESTION)
        else:
            sent = _all(await _receive(sessions, [_event(uid, next_message)]))

        assert "15:00" not in _text(sent), "前の日時の確認を出し直した"
        assert "16:00" in _text(sent), sent
        await press(sessions, uid, sent, "はい")
        booked = await _reservations(sessions, patient_id)
    assert [r.start_time.astimezone(line.JST).strftime("%H:%M") for r in booked] == ["16:00"]


# ─── 文の処理が終わる前に届いた、文字でない受信 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sticker", "image"])
async def test_something_sent_right_after_yes_waits_for_the_booking_and_does_not_bring_the_confirmation_back(kind):
    """「はい」のすぐあとのスタンプ・画像。予約の処理が終わるのを待ち、終わった確認も前の下書きも戻さない。"""
    sent: list[dict] = []

    async def fake_post(_client, _url, **kwargs):
        sent.extend((kwargs.get("json") or {}).get("messages") or [])
        return type("Response", (), {"status_code": 200, "text": "{}", "json": lambda self: {}})()

    async with clinic() as (sessions, _ids):
        uid, patient_id, _asked = await _confirming(sessions)
        with ExitStack() as stack:
            stack.enter_context(patch("app.api.line.settings.line_autopilot_enabled", True))
            stack.enter_context(patch("app.services.line_reply.settings.line_channel_access_token", "test-token"))
            stack.enter_context(patch("app.services.line_reply.httpx.AsyncClient.post", new=fake_post))
            stack.enter_context(patch("app.api.line._get_line_display_name", new=AsyncMock(return_value="見本")))
            stack.enter_context(patch("app.api.line.parse_line_message",
                                      new=AsyncMock(return_value={**_BASE_PARSE, "intent": "other", "polarity": "affirmative"})))
            async with sessions() as first, sessions() as second:
                await line._dispatch_line_event(
                    {**_event(uid, "text"), "message": {"type": "text", "text": "はい"}}, first
                )
                booked_reply = list(sent)
                following = asyncio.create_task(line._dispatch_line_event(_event(uid, kind), second))
                await asyncio.sleep(0.5)
                await first.commit()
                await following
                await second.commit()
        after = await _saved(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert [r.status for r in booked] == ["CONFIRMED"]
    assert "確定" in _text(booked_reply), booked_reply
    assert not _buttons(sent[len(booked_reply):]), "終わった確認をもう一度出した"
    assert after["mode"] == "idle" and after["draft"] == {} and not after["last_prompt"], after


# ─── 意味でしか分からない連絡への聞き返し（I6）のあとの、文字でない受信 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sticker", "image"])
async def test_yes_after_a_reshown_confirmation_answers_that_confirmation(kind):
    """聞き返しのあとに予約の確認を出し直したら、次の「はい」はその確認への答え。聞き返しへの答えと読まない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, asked = await _confirming(sessions)
        await _reserve(sessions, patient_id, ids["tokita"], _day(), "16:30", 60)
        await say(sessions, uid, "子どもが熱を出していて、行けるかどうか", {"intent": "other", "attendance": "unsure"})
        shown = _all(await _receive(sessions, [_event(uid, kind)]))
        sent, _ = await say(sessions, uid, "はい", {"intent": "other", "polarity": "affirmative"})
        after = await _saved(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert shown[-1:] == asked[-1:], shown
    assert "確定" in _text(sent), sent
    assert len(booked) == 2 and after["mode"] == "idle", (after, booked)
