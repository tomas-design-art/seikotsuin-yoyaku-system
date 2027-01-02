"""LINE自動予約：院の案内の質問（駐車場・服装・支払い方法など）への決まった答え（正解 A84・CD112・院長 2026-12-24）。

決めごと：
  - 答えは院長が決めた文だけ。AI はどの質問かを一覧から選ぶだけで、文は書かない
  - 手続きの途中なら、答えのあとに今の質問・確認・候補をそのまま出し直す。下書きも予約も動かさない（Q27）
  - 予約の希望・「はい」・料金の質問などと一緒なら、両方に1つの返信で応える（A63・D13）
  - 一覧に無い質問には答えを作らず、医院への電話を案内する（Q27）。PayPay などの QR コード決済も同じ（院長の答え待ち）
"""
from __future__ import annotations

import pytest

from app.agents.line_parser import LINE_PARSE_PROMPT, _normalize_result
from app.api import line
from app.services import clinic_faq
from app.services.clinic_context import build_price_guidance_message
from app.services.line_facts import classify_question
from app.services.open_price import CANCEL_FEE_GUIDANCE
from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import _buttons, _day, _patient, _set_state, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_menu_real_db import _menus_and_usual, _reservations
from tests.test_line_non_text_events_real_db import (
    _asked_for_a_day, _choosing, _confirming, _idle, _same_conversation, _saved,
)

QUESTION = {"intent": "question", "has_reservation_intent": False}
PARKING = "専用の駐車場はございません。お近くのコインパーキングをご利用ください。"


def asks(topic: str, quote: str, **read) -> dict:
    return {**QUESTION, "faq": [{"topic": topic, "quote": quote}], **read}


# ─── 一覧と読み取り ───


@pytest.mark.parametrize("topic, facts", [
    ("access", ["戸越4-5-9", "戸越公園駅", "戸越駅", "徒歩5分"]),
    ("insurance", ["急性の痛みやケガ"]),
    ("insurance_card", ["マイナ保険証", "ご利用いただけません"]),
    ("walk_in", ["ご予約なしでもお越しいただけます", "お時間どおり", "合間", "03-6426-6974", "窓口", "ご相談ください"]),
    ("first_visit_time", ["60〜90分"]),
    ("pain", ["痛みを伴う", "強さは調節"]),
    ("other_clinics", ["併用はできません"]),
    ("coupon", ["回数券はございます", "スタッフ"]),
    ("traffic_accident", ["窓口でのご負担はありません"]),
    ("payment", ["クレジットカード", "電子マネー"]),
    ("tax_deduction", ["医療費控除", "受付"]),
    ("work_accident", ["ご自身で請求"]),
    ("wheelchair", ["ベッドまで歩いて"]),
    ("home_visit", ["対応しておりません"]),
    ("last_reception", ["20:00", "18:00"]),
    ("phone", ["お電話ください", "03-6426-6974"]),
    ("phone_number", ["03-6426-6974"]),
])
def test_each_answer_says_what_the_clinic_decided(topic, facts):
    assert all(fact in clinic_faq.CLINIC_ANSWERS[topic].answer for fact in facts)


def test_the_answers_never_state_an_amount():
    assert not [topic for topic, item in clinic_faq.CLINIC_ANSWERS.items() if "円" in item.answer]


def test_only_the_topics_on_the_list_are_taken_from_the_ai():
    read = _normalize_result({"intent": "question", "faq": [
        {"topic": "parking", "quote": "駐車場は？"}, {"topic": "parking", "quote": "車で行けますか"},
        {"topic": "discount", "quote": "割引は？"}, "parking", {"topic": None}, {"topic": ["parking"]},
    ]}, None, {"faq": [{"topic": "coupon", "quote": "回数券"}]})
    assert read["faq"] == [{"topic": "parking", "quote": "駐車場は？"}]
    for broken in (None, "parking", {"topic": "parking"}):
        assert _normalize_result({"intent": "question", "faq": broken}, None, None)["faq"] == []


def test_the_prompt_lists_every_topic():
    assert "{faq_topics}" in LINE_PARSE_PROMPT
    assert all(f"- {topic}: " in clinic_faq.topics_for_prompt() for topic in clinic_faq.CLINIC_ANSWERS)


@pytest.mark.parametrize("text, quote, rest", [
    ("駐車場はありますか？", "駐車場はありますか？", ""),
    ("すみません、駐車場はありますか？", "駐車場はありますか", ""),
    ("こんにちは！ちなみに駐車場はありますか？よろしくお願いします。", "駐車場はありますか？", ""),
    ("はい、駐車場はありますか？", "駐車場はありますか？", "はい、"),
    ("明日の15時でお願いします。駐車場はありますか？", "駐車場はありますか？", "明日の15時でお願いします。"),
    ("明日の15時でお願いします。駐車場ありますか", "駐車場の有無", "明日の15時でお願いします。駐車場ありますか"),
])
def test_what_is_left_beside_the_question(text, quote, rest):
    assert clinic_faq.beside_the_question(text, [{"topic": "parking", "quote": quote}]) == rest


# ─── 質問だけ ───


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", list(clinic_faq.CLINIC_ANSWERS))
async def test_a_question_alone_gets_the_decided_answer_word_for_word(topic):
    words = "受付で聞けばよいのかもしれませんが、教えてください"
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        sent, _ = await say(sessions, uid, words, asks(topic, words))
        after = await _saved(sessions, uid)

    assert [m.get("text") for m in sent] == [clinic_faq.CLINIC_ANSWERS[topic].answer]
    assert after["mode"] == "idle" and after["failures"] == 0


@pytest.mark.asyncio
async def test_two_questions_are_answered_in_one_reply():
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        sent, _ = await say(sessions, uid, "駐車場はありますか？カードは使えますか？", {**QUESTION, "faq": [
            {"topic": "parking", "quote": "駐車場はありますか？"}, {"topic": "payment", "quote": "カードは使えますか？"},
        ]})

    assert len(sent) == 1 and PARKING in _text(sent) and "クレジットカード" in _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [{}, {"intent": "other"}, {"needs_human": True}])
@pytest.mark.parametrize("scene", [_confirming, _choosing, _asked_for_a_day])
async def test_a_question_in_the_middle_brings_the_same_question_back(scene, read):
    async with clinic() as (sessions, _ids):
        uid, *_, asked = await scene(sessions)
        before = await _saved(sessions, uid)
        sent, _ = await say(sessions, uid, "駐車場はありますか？", asks("parking", "駐車場はありますか？", **read))
        after = await _saved(sessions, uid)

    assert sent[0]["text"] == PARKING and sent[1:] == asked[-1:], sent
    _same_conversation(before, after)


@pytest.mark.asyncio
async def test_the_yes_after_the_answer_books():
    async with clinic() as (sessions, _ids):
        uid, patient_id, _asked = await _confirming(sessions)
        sent, _ = await say(sessions, uid, "保険は使えますか？", asks("insurance", "保険は使えますか？"))
        await press(sessions, uid, sent, "はい")
        booked = await _reservations(sessions, patient_id)

    assert [r.status for r in booked] == ["CONFIRMED"]


@pytest.mark.asyncio
async def test_a_question_while_cancelling_leaves_the_booking():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        rid = await _reserve(sessions, patient_id, ids["tokita"], _day(), "11:00", 60, menus["muscle"])
        asked, _ = await say(sessions, uid, "キャンセルしたいです", {"intent": "cancel"})
        sent, _ = await say(sessions, uid, "ちなみに予約なしでも行けますか？", asks("walk_in", "予約なしでも行けますか？"))
        kept = await _get(sessions, rid)

    assert sent[0]["text"] == clinic_faq.CLINIC_ANSWERS["walk_in"].answer and sent[1:] == asked[-1:]
    assert kept.status == "CONFIRMED"


# ─── ほかの用件と一緒 ───


@pytest.mark.asyncio
async def test_a_yes_beside_a_question_books_and_answers():
    async with clinic() as (sessions, _ids):
        uid, patient_id, _asked = await _confirming(sessions)
        sent, _ = await say(sessions, uid, "はい、駐車場はありますか？",
                            asks("parking", "駐車場はありますか？", polarity="affirmative"))
        booked = await _reservations(sessions, patient_id)

    assert [r.status for r in booked] == ["CONFIRMED"]
    assert _text(sent).count(PARKING) == 1 and "確定" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["new", "question"])
async def test_a_wish_beside_a_question_goes_on_with_the_answer(intent):
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        await _setup(sessions)
        day = _day(9)
        sent, _ = await say(
            sessions, uid, f"{day.month}/{day.day}の15時から予約したいです。駐車場はありますか？",
            asks("parking", "駐車場はありますか？", intent=intent, has_reservation_intent=True,
                 date=day.isoformat(), time="15:00"),
        )
        after = await _saved(sessions, uid)

    assert _text(sent).startswith(PARKING) and _text(sent).count(PARKING) == 1, _text(sent)
    assert after["mode"] in line._CONFIRM_FORM_MODES.values() and [b["label"] for b in _buttons(sent)] == ["はい", "いいえ"]


@pytest.mark.asyncio
async def test_the_price_and_a_question_are_both_answered():
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        sent, _ = await say(sessions, uid, "保険は使えますか？料金はいくらですか？", asks("insurance", "保険は使えますか？"))
        async with sessions() as db:
            price = await build_price_guidance_message(db)

    assert "各種健康保険" in _text(sent) and price in _text(sent)


@pytest.mark.asyncio
async def test_the_cancel_fee_and_a_question_are_both_answered():
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        sent, _ = await say(sessions, uid, "駐車場はありますか？キャンセル料はかかりますか？", asks("parking", "駐車場はありますか？"))

    assert PARKING in _text(sent) and CANCEL_FEE_GUIDANCE in _text(sent)


@pytest.mark.asyncio
async def test_the_cancel_fee_alone_gets_the_rule_of_the_clinic():
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        sent, _ = await say(sessions, uid, "キャンセル料はかかりますか？", QUESTION)

    assert [m.get("text") for m in sent] == [CANCEL_FEE_GUIDANCE]
    assert "キャンセル料はかかりません" in CANCEL_FEE_GUIDANCE and "当日のご予約のみ" in CANCEL_FEE_GUIDANCE


PHONE = clinic_faq.CLINIC_ANSWERS["phone"].answer


@pytest.mark.asyncio
@pytest.mark.parametrize("words, faq", [
    ("院内にWi-Fiはありますか？", []),
    ("PayPayは使えますか？", []),
    # 本物の Gemini が返した形：一覧で外してあっても「支払い方法」と読む（2026-12-25）
    ("PayPayは使えますか？", [{"topic": "payment", "quote": "PayPayは使えますか？"}]),
    ("ペイペイ払いできますか？", [{"topic": "payment", "quote": "ペイペイ払いできますか？"}]),
    ("支払いは楽天ペイやd払いでもいいですか？", [{"topic": "payment", "quote": "支払いは楽天ペイやd払いでもいいですか？"}]),
    ("ＱＲコード決済はできますか", [{"topic": "payment", "quote": "QRコード決済はできますか"}]),
])
async def test_a_question_that_is_not_on_the_list_is_sent_to_the_phone(words, faq):
    """答えの決まっていない質問は、答えを作らず、医院への電話を案内する（B7・Q27）。読めなかった返事とは数えない。"""
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        sent, _ = await say(sessions, uid, words, {**QUESTION, "confidence": "high", "faq": faq})
        after = await _saved(sessions, uid)

    assert [m.get("text") for m in sent] == [PHONE]
    assert after["mode"] == "idle" and after["failures"] == 0


@pytest.mark.asyncio
async def test_a_question_not_on_the_list_while_being_asked_for_a_day_keeps_the_conversation():
    async with clinic() as (sessions, _ids):
        uid, *_, asked = await _asked_for_a_day(sessions)
        before = await _saved(sessions, uid)
        sent, _ = await say(sessions, uid, "院内にWi-Fiはありますか？", {**QUESTION, "confidence": "high", "faq": []})
        after = await _saved(sessions, uid)

    assert sent[0]["text"] == PHONE and sent[1:] == asked[-1:], sent
    _same_conversation(before, after)


# 本物の Gemini の読み取りと同じ形：答えの決まっていない質問
UNLISTED = {**QUESTION, "confidence": "high", "faq": []}


async def _confirming_the_usual(sessions, ids) -> tuple[str, int, list[dict]]:
    """「いつもの内容でよろしいですか」を待っているところ。"""
    uid, patient_id = await _patient(sessions)
    await _menus_and_usual(sessions, ids, patient_id)
    asked, _ = await say(sessions, uid, "予約したいです", {"intent": "new", "date": _day().isoformat()})
    assert (await _saved(sessions, uid))["mode"] == "autopilot_confirm_usual", asked
    return uid, patient_id, asked


async def _with_a_booking(sessions, ids, *talk) -> tuple[str, int, list[dict]]:
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    await _reserve(sessions, patient_id, ids["tokita"], _day(), "11:00", 60, menus["muscle"])
    asked: list[dict] = []
    for words, read in talk:
        asked, _ = await say(sessions, uid, words, read)
    return uid, patient_id, asked


async def _in_scene(sessions, ids, mode: str) -> tuple[str, int, list[dict]]:
    if mode == "booking":
        return await _confirming(sessions)
    if mode == "usual":
        return await _confirming_the_usual(sessions, ids)
    cancel, change = ("キャンセルしたいです", {"intent": "cancel"}), ("予約を変更したいです", {"intent": "change"})
    at_three = ("15時でお願いします", {"intent": "change", "time": "15:00"})
    return await _with_a_booking(sessions, ids, *{
        "cancel": [cancel], "change": [change], "change_confirm": [change, at_three],
    }[mode])


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["院内にWi-Fiはありますか？", "ちなみに鍼もやってますか？"])
@pytest.mark.parametrize("scene", ["booking", "usual", "cancel", "change", "change_confirm"])
async def test_a_question_not_on_the_list_during_a_confirmation_is_answered_and_the_same_question_comes_back(scene, words):
    """確認の返事を待っている途中でも、質問に触れないまま確認だけを出し直さない（Q27）。予約も下書きも動かさない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, asked = await _in_scene(sessions, ids, scene)
        before, booked = await _saved(sessions, uid), [(r.id, r.status, r.start_time) for r in await _reservations(sessions, patient_id)]
        sent, _ = await say(sessions, uid, words, UNLISTED)
        after = await _saved(sessions, uid)
        kept = [(r.id, r.status, r.start_time) for r in await _reservations(sessions, patient_id)]

    assert asked and sent[0]["text"] == PHONE and sent[1:] == asked[-1:], sent
    _same_conversation(before, after)
    assert kept == booked


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [
    "はい？", "え？", "これは何ですか？", "どういう意味ですか？", "この内容で合ってますか？", "これで予約完了ですか？", "大丈夫ですか？",
    "本当に取れてますか？", "どうすればいいですか？", "もう一度お願いできますか？", "ほかにはありますか？", "Is this correct?", "什么意思？",
])
async def test_asking_about_the_confirmation_itself_only_brings_it_back(words):
    """確認そのものへの問い返しに「お電話ください」と返さない。今までどおり、同じ確認を出し直す。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _in_scene(sessions, ids, "booking")
        mode = (await _saved(sessions, uid))["mode"]
        sent, _ = await say(sessions, uid, words, UNLISTED)
        after = await _saved(sessions, uid)

    assert PHONE not in _text(sent), _text(sent)
    assert after["mode"] == mode and [b.get("label") for b in _buttons(sent)] == ["はい", "いいえ"], sent


@pytest.mark.asyncio
async def test_a_question_not_on_the_list_at_the_two_choices_is_answered_and_the_choices_come_back():
    async with clinic() as (sessions, ids):
        uid, patient_id, asked = await _with_a_booking(
            sessions, ids, (f"{_day(9).month}/{_day(9).day}の15時でお願いします", {"intent": "new", "date": _day(9).isoformat(), "time": "15:00"})
        )
        before = await _saved(sessions, uid)
        assert before["mode"] == line._ENTRY_CHOICE_MODE, asked
        sent, _ = await say(sessions, uid, "院内にWi-Fiはありますか？", UNLISTED)
        after = await _saved(sessions, uid)

    assert sent[0]["text"] == PHONE and sent[1:] == asked[-1:], sent
    _same_conversation(before, after)


@pytest.mark.parametrize("words, category", [
    # 施術やサービスの有無。営業時間の事実を渡すと、AI が「行っておりません」と作って答える
    ("鍼もやってますか？", None), ("ちなみに鍼もやってますか？", None), ("はりはやっていますか", None), ("はりやってますか", None), ("明日は鍼やってますか？", None),
    ("お灸ってやってます？", None), ("ヘッドスパとかやってますか", None), ("インソールの作成はやっていますか？", None),
    ("COCO整骨院さんは鍼もやってますか？", None), ("どんなメニューをやっていますか？", "menu_info"),
    # 開いているかの質問は、今までどおり営業時間
    ("やってますか？", "business_hours"), ("今日やってますか？", "business_hours"), ("いまやってますか", "business_hours"),
    ("明日はやっていますか？", "business_hours"), ("土日もやってますか？", "business_hours"), ("日曜もやってますか", "business_hours"),
    ("31日はやってますか？", "business_hours"), ("年末年始はやっていますか？", "business_hours"), ("お盆もやってますか？", "business_hours"),
    ("クリスマスってやってますか？", "business_hours"), ("夜遅くまでやってますか？", "business_hours"), ("夜もやってますか？", "business_hours"),
    ("何時くらいまでやってますか？", "business_hours"), ("まだやってますか？", "business_hours"), ("もうやってますか？", "business_hours"),
    ("明日は普通にやってますか？", "business_hours"), ("通常通りやっていますか？", "business_hours"), ("そちらはやってますか？", "business_hours"),
    ("整骨院さんやってますか？", "business_hours"), ("今日は台風ですがやってますか？", "business_hours"), ("雨でもやってますか？", "business_hours"),
    ("鍼は何時からやってますか？", "business_hours"),
])
def test_whether_a_treatment_is_offered_is_not_the_opening_hours(words, category):
    assert classify_question(words) == category


@pytest.mark.parametrize("words, category", [
    # 自分の予約の質問。予約ボードから答えられるので、答えの決まっていない質問（電話の案内）にしない
    ("いつの予約ですか？", "reservation_status"), ("いつのご予約でしたっけ", "reservation_status"), ("それっていつの予約？", "reservation_status"),
    ("何時の予約ですか", "reservation_status"), ("どの予約のことですか？", "reservation_status"), ("何の予約でしょうか", "reservation_status"),
    ("予約はいつですか？", "reservation_status"),
    # 前の日のお知らせのあとに来やすい、自分の予約の聞き直し（2026-12-31）
    ("次回はいつでしたっけ？", "reservation_status"), ("次はいつですか？", "reservation_status"),
    ("次回って何日だっけ", "reservation_status"), ("今度はいつでしたか", "reservation_status"),
    ("何時からでしたっけ？", "reservation_status"), ("明日って何時でしたっけ？", "reservation_status"),
    ("明日は何時からだったっけ", "reservation_status"),
    ("次はいつ空いてますか？", "availability"), ("次回はいつがいいですか？", None),
    ("明日は何時まででしたっけ？", "business_hours"), ("明日は何時からやってますか？", "business_hours"),
    # これから取る枠の空きの質問は、今までどおり
    ("いつの予約が空いてますか？", "availability"), ("いつの予約なら取れますか？", None), ("どの予約でしたら空いてますか", "availability"),
    ("何時の予約だと空いてますか", "availability"), ("何時の予約ですと空いてますか", "availability"),
])
def test_asking_which_booking_it_is_is_about_ones_own_booking(words, category):
    assert classify_question(words) == category


@pytest.mark.asyncio
async def test_whether_a_treatment_is_offered_is_sent_to_the_phone():
    """「鍼もやってますか？」。決まりの無いことを、行っている・行っていないと答えない（B7）。"""
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        sent, _ = await say(sessions, uid, "鍼もやってますか？", UNLISTED)

    assert [m.get("text") for m in sent] == [PHONE]


@pytest.mark.asyncio
async def test_a_question_the_ai_could_not_read_still_gets_the_retry_guidance():
    """AI が自信の無い読み取りで質問としたもの（「え？」）は、これまでどおり やり直しの案内（I1）。"""
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        sent, _ = await say(sessions, uid, "え？どういう？", {**QUESTION, "confidence": "low", "faq": []})
        after = await _saved(sessions, uid)

    assert "最初からやり直してください" in _text(sent) and after["failures"] == 1


def test_a_qr_payment_beside_another_question_is_sent_to_the_phone():
    read = {"faq": [{"topic": "parking", "quote": "駐車場は？"}, {"topic": "payment", "quote": "PayPayは？"}]}
    topics = clinic_faq.topics_asked("駐車場は？PayPayは？", read)
    assert [item["topic"] for item in topics] == ["parking", "phone"]
    assert clinic_faq.answer_for(topics) == PARKING + "\n\n" + PHONE
    both = {"faq": [{"topic": "phone", "quote": "腰が痛い"}, {"topic": "payment", "quote": "PayPayは？"}]}
    assert [item["topic"] for item in clinic_faq.topics_asked("腰が痛い。PayPayは？", both)] == ["phone"]


@pytest.mark.parametrize("words", ["カードは使えますか？", "Suicaで払えますか", "iDかQUICPayは使えますか", "支払い方法は？", "電子マネーOK？"])
def test_cards_and_electronic_money_keep_the_decided_answer(words):
    assert [item["topic"] for item in clinic_faq.topics_asked(words, asks("payment", words))] == ["payment"]


@pytest.mark.parametrize("text, kept", [
    ("何時までやっていますか？", False), ("土曜は何時までですか", False), ("最終受付は何時ですか？", True), ("受付は何時まで？", True),
])
def test_the_opening_hours_are_not_answered_with_the_last_reception(text, kept):
    """「何時までやっていますか」は、AI が最終受付と読んでも、予約ボードの営業時間で答える（A33）。"""
    assert bool(clinic_faq.topics_asked(text, asks("last_reception", text))) is kept
    assert clinic_faq.topics_asked("駐車場はありますか", asks("parking", "駐車場はありますか"))


# ─── 本人確認の途中 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("words, topic", [
    ("駐車場はありますか？", "parking"), ("保険は使えますか？", "insurance"), ("予約なしでも大丈夫ですか？", "walk_in"),
])
async def test_a_question_before_the_name_is_answered_and_the_name_is_asked_again(words, topic):
    uid = "U-faq-setup"
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        sent, _ = await say(sessions, uid, words, asks(topic, words))
        after = await _state(sessions, uid)

    assert clinic_faq.CLINIC_ANSWERS[topic].answer in _text(sent), _text(sent)
    assert "お名前" in _text(sent) and "電話番号" in _text(sent)
    assert after["mode"] == "autopilot_setup_name_phone" and not after["draft"].get("setup_name")


# ─── 医院の電話番号・予約なしの来院（正解 B10・B11。オーナー 2026-12-25） ───

NUMBER = "03-6426-6974"


def test_the_walk_in_answer_is_not_a_flat_statement_of_priority():
    assert "予約優先" not in clinic_faq.CLINIC_ANSWERS["walk_in"].answer


@pytest.mark.parametrize("words", [
    "電話番号は？", "電話番号教えて", "だから電話番号教えて", "医院に電話したいから、電話番号教えて", "そちらの電話番号を知りたいです",
    "電話番号わかりますか", "電話番号", "お電話番号を教えていただけますか？", "電話したいんですが何番ですか？",
])
@pytest.mark.parametrize("read", [
    {**QUESTION, "faq": [{"topic": "phone", "quote": "電話番号"}]}, {**QUESTION, "faq": []}, {"intent": "other"},
])
def test_asking_for_the_number_is_never_sent_to_the_phone_without_it(words, read):
    """AI が「電話で承る用件」と読んでも、どの質問とも読まなくても、番号を答える。"""
    assert [item["topic"] for item in clinic_faq.topics_asked(words, read)] == ["phone_number"]


@pytest.mark.parametrize("words", [
    "電話番号が変わりました", "電話番号は090-0000-0000です", "登録してある電話番号は何番ですか", "私の電話番号わかりますか", "電話番号を変更したい",
    "明日電話します", "15時でお願いします",
])
def test_talking_about_ones_own_number_is_not_asking_for_the_clinics(words):
    assert clinic_faq.topics_asked(words, {"intent": "question", "faq": []}) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scene", [_confirming, _choosing, _asked_for_a_day])
@pytest.mark.parametrize("words", ["電話番号は？", "医院に電話したいから、電話番号教えて"])
async def test_the_number_is_answered_and_the_same_question_comes_back(monkeypatch, scene, words):
    """2026-12-25 の実機：番号を尋ねた文を「手続きをやめる」と読んで、下書きを捨てた。"""
    async def stop(*_args, **_kwargs):
        return {"action": "abandon_booking", "confidence": "high"}

    async with clinic() as (sessions, _ids):
        uid, *_, asked = await scene(sessions)
        before = await _saved(sessions, uid)
        monkeypatch.setattr(line, "classify_conversation_control", stop)
        sent, _ = await say(sessions, uid, words, asks("phone", words))
        after = await _saved(sessions, uid)

    assert sent[0]["text"] == clinic_faq.CLINIC_ANSWERS["phone_number"].answer and sent[1:] == asked[-1:], sent
    _same_conversation(before, after)


@pytest.mark.asyncio
async def test_a_yes_with_the_question_about_the_number_still_books():
    async with clinic() as (sessions, _ids):
        uid, patient_id, _asked = await _confirming(sessions)
        sent, _ = await say(
            sessions, uid, "はい。電話番号は？", asks("phone", "電話番号は？", polarity="affirmative")
        )
        booked = await _reservations(sessions, patient_id)

    assert [r.status for r in booked] == ["CONFIRMED"] and NUMBER in _text(sent), _text(sent)


def test_every_guidance_to_call_the_clinic_carries_the_number():
    """「医院に直接お電話ください」と書いて番号を書かない場所を、もう作らない（正解 B10）。"""
    from pathlib import Path

    app = Path(line.__file__).parents[1]
    bare = [
        f"{path.name}:{number}"
        for path in sorted(app.rglob("*.py"))
        for number, row in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "直接お電話ください" in row and not row.lstrip().startswith(("#", "-"))
        and "CLINIC_PHONE" not in row and "keep" not in row
    ]
    assert not bare, bare


@pytest.mark.parametrize("text, answered_with", [
    ("女性スタッフの指名はできますか？", "phone"),
    ("女性の先生を指名できますか", "phone"),
    ("男性の施術者を指名したいのですが、できますか", "phone"),
    ("女性を指名できますか？", "phone"),
    ("先生の指名はできますか？", "nomination"),
    ("女性でも指名できますか？", "nomination"),
])
def test_a_wish_for_a_woman_or_a_man_is_not_answered_with_you_can_nominate(text, answered_with):
    """女性・男性の施術者がいるかは答えの一覧に無い。「ご指名は可能です」と答えると、いると受け取られる（原則3・Q27）。"""
    assert [item["topic"] for item in clinic_faq.topics_asked(text, asks("nomination", text))] == [answered_with]
