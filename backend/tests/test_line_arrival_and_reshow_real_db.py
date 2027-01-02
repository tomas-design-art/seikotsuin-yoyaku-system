"""LINE自動予約：早く着く連絡と、料金・別の質問・画像のあとの出し直しを、本物の PostgreSQL と
実際のメッセージ処理で固定する。

決めごと：
  - 早く着く連絡は、予約・変更の依頼ではなく、ただの連絡として受ける（I4・A89 と同じ役目。早く着くことの決めは
    無いので Claude Code が決めたこと）。「30分早めたい」のように頼む文は、開始をずらす変更（F9）
  - 料金・別の質問・画像のあとは、今の質問・確認・候補・入口のボタンをそのまま出し直す（Q27・B6・Q28・Q32）
  - 料金は決まった文だけ。あとから連絡する・スタッフが返す、とは約束しない（B6・A10・I3・CD59・CD74）
"""
from __future__ import annotations

import re
from datetime import timedelta
from unittest.mock import patch

import pytest

from app.api import line
from app.services.clinic_context import build_price_guidance_message
from app.services.line_facts import classify_question
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import ENTRY_CHOICES, MENU_KINDS, _reserve
from tests.test_line_change_cancel_real_db import YES, _buttons, _day, _patient, _set_state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_e2e_findings_real_db import _usual_patient
from tests.test_line_menu_real_db import _reservations
from tests.test_line_non_text_events_real_db import (
    PLEASE_WRITE,
    _all,
    _choosing,
    _event,
    _forget_recent_messages,  # noqa: F401  （重複除けの記録を、テストごとに空にする）
    _receive,
    _saved,
)
from tests.test_line_shift_and_reshow_real_db import (
    CHANGE,
    NEW,
    OTHER,
    YES_NO,
    _confirming_new,
    _labels,
    _one_booking,
    _pending,
)

THANKS = "ご連絡ありがとうございます"
IN_CHAT = "このチャットで承れます"
# 本物の Gemini の読み（「30分早めに行きます」を、30分の新しい予約と読む）
READ_AS_NEW = {"intent": "new", "duration_minutes": 30, "has_reservation_intent": True}


def _unmoved(before, after) -> bool:
    return [(r.id, r.start_time, r.end_time, r.practitioner_id, r.status) for r in before] == [
        (r.id, r.start_time, r.end_time, r.practitioner_id, r.status) for r in after
    ]


def _begins(reservation) -> str:
    return reservation.start_time.astimezone(JST).strftime("%H:%M")


# ─── 早く着く連絡 ───


@pytest.mark.parametrize("text", [
    "30分早めに行きます",
    "30分早く行きます",
    "10分早く着きます",
    "10分くらい早めに着きそうです",
    "早めに伺います",
    "少し早く到着しました",
    "30分早く着きますのでよろしくお願いします",
    "10分早く着いてしまいました",
    "予約の10分前に着きます",
    "15時の予約ですが、30分早く向かいます。",
    "少し早く着きますから、よろしくお願いします",
    "10分前には行くと思います",
])
def test_reads_an_early_arrival(text):
    assert line._tells_early_arrival(text)


@pytest.mark.parametrize("text", [
    # 頼む文・尋ねる文（F9 の変更、または別の用件）
    "30分早めたいです",
    "30分早くしてほしい",
    "30分早く行きたいです",
    "30分早く行ってもいいですか？",
    "30分早く行けますか",
    "30分早く着くので、予約の時間を変更してください",
    "30分早く着くので、30分早めてください",
    "早く着くのでキャンセルしてください",
    "もっと早く行きたい",
    "もう少し早い時間がいいです",
    # 早く着く話ではない文
    "10分遅れます",
    "15時に行きます",
    "明日行きます",
    "仕事が早く終わったら行きます",
    "早く着いたら連絡します",
    "30分前に予約しました",
    "1時間前に伺いました",
    "",
])
def test_does_not_read_a_request_as_an_early_arrival(text):
    assert not line._tells_early_arrival(text)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["30分早めに行きます", "10分早く着きます", "30分早く着きますのでよろしくお願いします"])
async def test_an_early_arrival_is_only_acknowledged(text):
    async with clinic() as (sessions, ids):
        uid, patient_id, _rid, _menus = await _one_booking(sessions, ids)
        before = await _reservations(sessions, patient_id)
        sent, _ = await say(sessions, uid, text, READ_AS_NEW)
        after = await _reservations(sessions, patient_id)
        saved = await _saved(sessions, uid)

    assert THANKS in _text(sent) and IN_CHAT in _text(sent), _text(sent)
    assert "お電話" not in _text(sent) and "施術時間が短く" not in _text(sent) and not _buttons(sent), _text(sent)
    assert _unmoved(before, after) and saved["failures"] == 0
    assert "autopilot_change_start_time_iso" not in saved["draft"] and not saved["request_id"]


@pytest.mark.asyncio
async def test_after_the_acknowledgement_a_thank_you_ends_it_and_a_time_is_a_change():
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        await say(sessions, uid, "30分早めに行きます", READ_AS_NEW)
        ended, _ = await say(sessions, uid, "わかりました", OTHER)
        await say(sessions, uid, "30分早めに行きます", READ_AS_NEW)
        asked, _ = await say(sessions, uid, "やっぱり15時からにしてください", {**CHANGE, "time": "15:00"})
        saved = await _saved(sessions, uid)

    assert "お気をつけて" in _text(ended) and not _buttons(ended)
    assert _labels(asked) == YES_NO and _pending(saved)[0] == "15:00"


@pytest.mark.asyncio
async def test_with_two_bookings_it_does_not_ask_which_one():
    """2件あっても、どの予約かは聞かない（Q31）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _rid, menus = await _one_booking(sessions, ids)
        await _reserve(
            sessions, patient_id, ids["ueda"], _day(9), "15:00", 60, menus["muscle"], menus["self_pay_color"]
        )
        sent, _ = await say(sessions, uid, "10分早く着きます", READ_AS_NEW)
        saved = await _saved(sessions, uid)

    assert THANKS in _text(sent) and IN_CHAT in _text(sent) and "どのご予約" not in _text(sent), _text(sent)
    assert not _buttons(sent) and saved["mode"] == "idle"


@pytest.mark.asyncio
async def test_without_a_booking_it_asks_to_call_and_books_nothing():
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _usual_patient(sessions, ids)
        sent, _ = await say(sessions, uid, "30分早めに行きます", READ_AS_NEW)
        saved = await _saved(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert "お電話ください" in _text(sent) and not _buttons(sent), _text(sent)
    assert not booked and saved["draft"] == {}


@pytest.mark.asyncio
async def test_a_day_without_a_booking_is_not_an_early_arrival():
    """予約の無い日を言っている「◯日の14時に早めに行きます」は、来たい日時の話。連絡として終えない。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _usual_patient(sessions, ids)
        day = _day(6)
        sent, _ = await say(
            sessions, uid, f"{day.month}/{day.day}の14時に早めに行きます", {**NEW, "date": day.isoformat(), "time": "14:00"}
        )

    assert _buttons(sent) and "お電話" not in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["30分早めたいです", "30分早くしてほしいです", "30分早く行きたいです"])
async def test_asking_to_come_earlier_is_still_a_change(text):
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        sent, _ = await say(sessions, uid, text, CHANGE)
        saved = await _saved(sessions, uid)

    assert _labels(sent) == YES_NO and _pending(saved)[:2] == ("12:30", "13:30"), _text(sent)


@pytest.mark.asyncio
async def test_an_early_arrival_while_confirming_a_new_booking_keeps_the_confirmation():
    async with clinic() as (sessions, ids):
        uid, patient_id, _day_ = await _confirming_new(sessions, ids)
        before = await _saved(sessions, uid)
        sent, _ = await say(sessions, uid, "30分早く着きます", READ_AS_NEW)
        after = await _saved(sessions, uid)
        untouched = await _reservations(sessions, patient_id)
        await press(sessions, uid, sent, "はい")
        booked = await _reservations(sessions, patient_id)

    assert THANKS in sent[0]["text"] and "お電話" not in _text(sent) and "14:30" not in _text(sent), _text(sent)
    assert sent[1:] == before["last_prompt"] and _labels(sent[1:]) == YES_NO
    assert (after["mode"], after["draft"], after["request_id"]) == (before["mode"], before["draft"], before["request_id"])
    assert not untouched and [_begins(r) for r in booked] == ["15:00"]


@pytest.mark.asyncio
async def test_an_early_arrival_while_choosing_keeps_the_choices():
    async with clinic() as (sessions, _ids):
        uid, asked = await _choosing(sessions)
        before = await _saved(sessions, uid)
        sent, _ = await say(sessions, uid, "10分早く着きます", READ_AS_NEW)
        after = await _saved(sessions, uid)

    assert THANKS in sent[0]["text"] and sent[1:] == asked[-1:], _text(sent)
    assert (after["mode"], after["draft"]) == (before["mode"], before["draft"])


@pytest.mark.asyncio
async def test_an_early_arrival_while_confirming_a_change_keeps_the_new_time():
    async with clinic() as (sessions, ids):
        uid, patient_id, *_ = await _one_booking(sessions, ids)
        await say(sessions, uid, "16時に変更したいです", {**CHANGE, "time": "16:00"})
        before = await _saved(sessions, uid)
        sent, _ = await say(sessions, uid, "30分早く着きます", READ_AS_NEW)
        after = await _saved(sessions, uid)
        await press(sessions, uid, sent, "はい")
        moved = await _reservations(sessions, patient_id)

    assert THANKS in sent[0]["text"] and IN_CHAT in sent[0]["text"], _text(sent)
    assert _pending(before)[0] == _pending(after)[0] == "16:00" and _labels(sent) == YES_NO
    assert [_begins(r) for r in moved] == ["16:00"]


@pytest.mark.asyncio
async def test_an_early_arrival_after_the_late_notice_is_acknowledged_again():
    """遅れる連絡への案内のあと「やっぱり10分早く着きます」。変更の確認にしない。同じ案内を2つ並べない。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        await say(sessions, uid, "10分ほど遅れそうです", CHANGE)
        sent, _ = await say(sessions, uid, "やっぱり10分早く着きます", CHANGE)

    assert len(sent) == 1 and THANKS in _text(sent) and "施術時間が短く" not in _text(sent) and not _buttons(sent)


# ─── 料金・別の質問・画像のあとの出し直し ───

QUESTION = {"intent": "question", "has_reservation_intent": False}
HOURS = "診療時間は9:00〜21:00です。"
PRICE = "料金はいくらですか？"


async def _ask_hours(sessions, uid, text="何時まで開いてますか？", parse=None):
    """予約と別の質問をする。答えの文だけ固定し（本物の Gemini は呼ばない）、送る形は本物の処理のまま。"""
    original = line._compose_autopilot_reply

    async def answered(situation, *args, **kwargs):
        return HOURS if situation == "answer_question" else await original(situation, *args, **kwargs)

    with patch("app.api.line._compose_autopilot_reply", answered):
        sent, _ = await say(sessions, uid, text, parse or QUESTION)
    return sent


async def _price(sessions, uid):
    sent, _ = await say(sessions, uid, PRICE, QUESTION)
    return sent


async def _guidance(sessions) -> str:
    async with sessions() as db:
        return await build_price_guidance_message(db)


async def _image(sessions, uid) -> list[dict]:
    return _all(await _receive(sessions, [_event(uid, "image")]))


@pytest.mark.asyncio
async def test_the_two_entry_buttons_come_back_after_other_questions():
    """［新しく予約する］［予約を変更する］を聞いたところ（P08）。料金・診療時間・画像のあとも、同じボタンを出し直す（Q27・B6）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        asked, _ = await say(sessions, uid, "予約/変更", {"intent": "new"})
        assert _labels(asked) == ENTRY_CHOICES
        first, second = await _price(sessions, uid), await _price(sessions, uid)
        hours = await _ask_hours(sessions, uid)
        image = await _image(sessions, uid)
        saved = await _saved(sessions, uid)
        sent, _ = await press(sessions, uid, image, "予約を変更する")
        guidance = await _guidance(sessions)

    assert first == second == [{"type": "text", "text": guidance}, *asked]
    assert hours == [{"type": "text", "text": HOURS}, *asked]
    assert PLEASE_WRITE in image[0]["text"] and image[1:] == asked
    assert saved["mode"] == "idle" and saved["draft"].get("autopilot_offer") is None
    assert "どのようにご変更" in _text(sent)


@pytest.mark.asyncio
async def test_the_menu_buttons_come_back_after_the_price():
    async with clinic() as (sessions, ids):
        uid, *_ = await _usual_patient(sessions, ids)
        asked, _ = await say(sessions, uid, "予約/変更", {"intent": "new"})
        assert _labels(asked)[1:] == MENU_KINDS
        price = await _price(sessions, uid)
        hours = await _ask_hours(sessions, uid)
        sent, _ = await press(sessions, uid, hours, "自費診療")

    assert price[1:] == hours[1:] == asked and len(price) == 2
    assert _text(sent) and "終了しています" not in _text(sent)


@pytest.mark.asyncio
async def test_the_date_question_comes_back_for_a_first_visit():
    """初回の人に日時を聞いたところ（P06）。ボタンの無い質問は、画像のあとに付け直さない（質問は画面に残っている・Q28）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        asked, _ = await say(sessions, uid, "予約/変更", {"intent": "new"})
        price = await _price(sessions, uid)
        image = await _image(sessions, uid)
        hours = await _ask_hours(sessions, uid)

    assert "ご希望日" in _text(asked) and price[1:] == hours[1:] == asked
    assert len(image) == 1 and PLEASE_WRITE in _text(image)


@pytest.mark.asyncio
async def test_the_entry_question_is_not_brought_back_after_another_reply_or_on_the_next_day():
    """入口の質問を出し直すのは、それが最後の質問のとき・その日のうちだけ（途中の会話を残す決め Q43 に合わせた）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        await say(sessions, uid, "予約/変更", {"intent": "new"})
        async with sessions() as db:
            await line.set_context_value(
                db, uid, line._ENTRY_ASKED_AT_KEY, (line.now_jst() - timedelta(days=1)).isoformat()
            )
            await db.commit()
        next_day = await _price(sessions, uid)
        await say(sessions, uid, "予約/変更", {"intent": "new"})
        await say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        another, _ = await say(sessions, uid, "はい", YES)
        after_another = await _price(sessions, uid)

    assert "キャンセルしました" in _text(another)
    assert len(next_day) == len(after_another) == 1 and not _buttons(next_day) and not _buttons(after_another)


@pytest.mark.asyncio
async def test_the_choices_come_back_after_a_question_and_stay_the_current_question():
    """候補を選んでいる途中の「何時まで開いてますか」。答えのあとに候補を出し直し、次に出し直すのも候補（答えの文ではない）。"""
    async with clinic() as (sessions, _ids):
        uid, asked = await _choosing(sessions)
        before = await _saved(sessions, uid)
        hours = await _ask_hours(sessions, uid)
        after = await _saved(sessions, uid)
        price = await _price(sessions, uid)
        image = await _image(sessions, uid)

    assert hours == [{"type": "text", "text": HOURS}, *asked[-1:]], _text(hours)
    assert after["last_prompt"] == before["last_prompt"] == asked[-1:]
    assert after["mode"] == before["mode"] and after["draft"]["autopilot_offer"] == before["draft"]["autopilot_offer"]
    assert price[1:] == image[1:] == asked[-1:] and after["failures"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("text, offset", [("何時まで開いてますか？", None), ("{day}は休みですか？", 8)])
async def test_a_question_while_confirming_is_answered_and_the_confirmation_comes_back(text, offset):
    """確認の途中の営業時間・休診日の質問（P20×A33）。答えてから同じ確認を出し直す。聞かれた日に確認を差し替えない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _date = await _confirming_new(sessions, ids)
        before = await _saved(sessions, uid)
        asked_day = _day(offset) if offset else None
        parse = {**QUESTION, "date": asked_day.isoformat()} if asked_day else QUESTION
        if asked_day:
            text = text.format(day=f"{asked_day.month}/{asked_day.day}")
        for _ in range(4):  # 何度尋ねても、分からない返事に数えない
            hours = await _ask_hours(sessions, uid, text, parse)
        await press(sessions, uid, hours, "はい")
        booked = await _reservations(sessions, patient_id)

    assert hours == [{"type": "text", "text": HOURS}, *before["last_prompt"]] and _labels(hours) == YES_NO
    assert [(_begins(r), r.start_time.astimezone(JST).date()) for r in booked] == [("15:00", _date)]


@pytest.mark.asyncio
async def test_a_question_during_a_change_is_answered_and_the_change_goes_on():
    """変更の途中の営業時間の質問（P31・P34×A33）。答えてから、日時の聞き直し・変更の確認を出し直す。予約は動かない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, *_ = await _one_booking(sessions, ids)
        entry, _ = await say(sessions, uid, "予約/変更", {"intent": "new"})
        asked, _ = await press(sessions, uid, entry, "予約を変更する")
        which = await _ask_hours(sessions, uid)
        confirming, _ = await say(sessions, uid, "30分遅らせたい", CHANGE)
        assert _labels(confirming) == YES_NO, _text(confirming)
        before = await _reservations(sessions, patient_id)
        hours = await _ask_hours(sessions, uid)
        after = await _reservations(sessions, patient_id)
        await press(sessions, uid, hours, "はい")
        moved = await _reservations(sessions, patient_id)

    assert which == [{"type": "text", "text": HOURS}, *asked[-1:]]
    assert hours == [{"type": "text", "text": HOURS}, *confirming[-1:]] and _unmoved(before, after)
    assert [_begins(r) for r in moved] == ["13:30"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text, parse", [
    ("はい、ちなみに何時まで開いてますか？", {**QUESTION, "polarity": "affirmative"}),
    ("16時でも開いてますか？", {**QUESTION, "time": "16:00"}),
])
async def test_an_answer_or_a_wish_beside_the_hours_is_not_swallowed(text, parse):
    """はい・時刻の希望が一緒の文は、営業時間だけの質問として受けない（これまでの確認の処理が受ける）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _confirming_new(sessions, ids)
        sent = await _ask_hours(sessions, uid, text, parse)

    assert HOURS not in _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, draft, asks, again", [
    ("autopilot_setup_name_phone", {}, "お名前をフルネームで入力し", ["入力をやり直す"]),
    ("autopilot_setup_name_phone", {"setup_name": "見本 太郎"}, "登録済みのお電話番号", ["入力をやり直す"]),
    ("autopilot_setup_name_phone", {"setup_phone": "09011112222"}, "お名前をフルネームで入力してください", ["入力をやり直す"]),
    ("autopilot_setup_reading_birth", {"setup_name": "見本 太郎", "setup_phone": "09011112222"},
     "読み仮名と生年月日", ["入力をやり直す"]),
    ("autopilot_setup_confirm_new", {"setup_name": "見本 太郎", "setup_phone": "09011112222"},
     "新規登録として進める場合は「はい」", ["はい", "入力をやり直す"]),
])
async def test_the_price_while_entering_identity_is_answered_and_the_same_input_is_asked_once(mode, draft, asks, again):
    """本人確認の途中の料金の質問（P36〜P38×A32・B6・Q32）。決まった文のあと、いまの入力の質問を1回だけ続ける。"""
    async with clinic() as (sessions, _ids):
        uid = "U-price-while-identity"
        await _set_state(sessions, uid, mode, draft)
        first, _ = await say(sessions, uid, PRICE, QUESTION)
        second, _ = await say(sessions, uid, "料金を教えてください", QUESTION)
        saved = await _saved(sessions, uid)
        guidance = await _guidance(sessions)

    for sent in (first, second):
        assert len(sent) == 2 and sent[0]["text"] == guidance, _text(sent)
        assert asks in sent[1]["text"] and _labels(sent) == again
        assert "ご利用ありがとうございます" not in _text(sent) and "うまく読み取れません" not in _text(sent)
    assert saved["mode"] == mode and saved["draft"] == draft


@pytest.mark.asyncio
async def test_a_button_press_ends_the_wait_for_the_answer_about_attendance():
    """行けるかどうかの聞き返し（I6）のあと、確認の［はい］を押した。聞き返しの返事はもう待たない（次の一言を変更の依頼と読まない）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        asked, _ = await say(sessions, uid, "予約/変更", {"intent": "new"})
        await say(
            sessions, uid, "電車が止まってて間に合わないかも",
            {"intent": "other", "has_reservation_intent": False, "attendance": "unsure"},
        )
        waiting = await _saved(sessions, uid)
        await press(sessions, uid, asked, "新しく予約する")
        saved = await _saved(sessions, uid)

    assert waiting["context"].get("i6_pending") and not saved["context"].get("i6_pending")


# ─── 遅れる・早く着く連絡への案内のあと（まだ何も聞いていないところ・P32） ───

NOTICES = [("30分早めに行きます", READ_AS_NEW), ("10分ほど遅れそうです", {**OTHER, "needs_human": True})]


@pytest.mark.asyncio
@pytest.mark.parametrize("notice", NOTICES, ids=["early", "late"])
@pytest.mark.parametrize("text, said", [
    ("{day}の15時に予約したいです", {"time": "15:00"}),
    ("{day}の15時で予約お願いします", {"time": "15:00"}),
    ("いつもので{day}の午後にお願いします", {"time": "14:00", "constraints": ["window:12:00-24:00"]}),
    ("新しく予約したいです", None),
    ("次の予約も取りたいです", None),
    ("Can I book for {day} at 3pm?", {"time": "15:00"}),
])
async def test_after_the_notice_a_new_booking_never_moves_the_one_they_have(notice, text, said):
    """新しい予約を指す言葉があれば、新しい予約として進める。今ある予約を動かす確認を出さない（IN45・P32 の A26・A46・A81・A94）。

    AI は、案内のあとの文を変更と読むことがある（今ある予約の話の途中だと伝えているため）。言葉で決める。
    """
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, _menus = await _one_booking(sessions, ids)
        before = await _reservations(sessions, patient_id)
        await say(sessions, uid, *notice)
        day = _day(9)
        asked, _ = await say(
            sessions, uid, text.format(day=f"{day.month}/{day.day}"),
            {**CHANGE, **({"date": day.isoformat(), **said} if said else {})},
        )
        saved = await _saved(sessions, uid)
        for _ in range(4):
            if "はい" not in _labels(asked):
                break
            asked, _ = await press(sessions, uid, asked, "はい")
        after = await _reservations(sessions, patient_id)

    assert "変更" not in _text(asked) and "お気をつけて" not in _text(asked), _text(asked)
    assert not saved["mode"].startswith("autopilot_change") and "autopilot_change_reservation_id" not in saved["draft"]
    assert _unmoved(before, [r for r in after if r.id == rid])
    if "午後" in text:
        starts = re.findall(r"(\d{1,2}):\d{2}〜", _text(asked))
        assert starts and all(int(hour) >= 12 for hour in starts), _text(asked)


@pytest.mark.parametrize("text, said, another", [
    ("今の予約とは別に、もう1件予約したいです", {}, True),
    ("この前と同じ感じで来週お願いします", {"date": "2027-01-08"}, True),
    ("予約したいのですが、空いていますか？", {}, True),
    # 今ある予約の話のまま
    ("今日の予約お願いします", {}, False),
    ("いつもの先生で15時にお願いします", {"time": "15:00"}, False),
    ("前回と同じ時間でお願いします", {"date": "2027-01-08"}, False),
    ("新しい時間は15時でお願いします", {"time": "15:00"}, False),
    ("予約し直したいです", {}, False),
    ("予約したい時間が変わったので、変更してください", {}, False),
    ("予約したいところですが、キャンセルします", {}, False),
    ("今の予約を新しく15時にしたいです", {"time": "15:00"}, False),
    ("I want to move my booking to 3pm", {"time": "15:00"}, False),
])
def test_what_counts_as_another_booking(text, said, another):
    assert line._asks_for_another_booking(text, {"intent": "other", **said}) is another


@pytest.mark.asyncio
@pytest.mark.parametrize("notice", NOTICES, ids=["early", "late"])
@pytest.mark.parametrize("text, parse, start", [
    ("15時にしてください", {**NEW, "time": "15:00"}, "15:00"),
    ("30分早めたいです", CHANGE, "12:30"),
    ("予約したい時間を15時に変更してください", {**CHANGE, "time": "15:00"}, "15:00"),
])
async def test_after_the_notice_a_time_alone_is_still_a_change(notice, text, parse, start):
    """新しい予約を指す言葉が無い文・変更だと言っている文は、今ある予約の変更のまま（Q21・Q31）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        await say(sessions, uid, *notice)
        asked, _ = await say(sessions, uid, text, parse)
        saved = await _saved(sessions, uid)

    assert _labels(asked) == YES_NO and _pending(saved)[0] == start, _text(asked)


@pytest.mark.asyncio
@pytest.mark.parametrize("notice", NOTICES, ids=["early", "late"])
@pytest.mark.parametrize("text, parse, category", [
    ("何時までやっていますか？", QUESTION, "business_hours"),
    ("日曜日は休みですか？", QUESTION, "business_hours"),
    ("私の予約はいつですか？", QUESTION, "reservation_status"),
    ("見本 時田先生は明日お休みですか？", {**QUESTION, "practitioner": "見本 時田", "date": "明日"}, "practitioner_schedule"),
])
async def test_after_the_notice_a_question_gets_the_facts_and_a_change_is_still_open(notice, text, parse, category):
    """営業時間・先生の休み・自分の予約の質問には、予約ボードの事実で答える。変更は受けられるまま（P32 の A33・A34・A83）。"""
    if parse.get("date"):
        parse = {**parse, "date": _day(1).isoformat()}
    original, answered = line._compose_autopilot_reply, []

    async def with_facts(situation, context, *args, **kwargs):
        if situation in {"answer_question", "reservation_status"}:
            answered.append(context.get("category"))
            return "予約ボードの事実です。"
        return await original(situation, context, *args, **kwargs)

    async with clinic() as (sessions, ids):
        uid, patient_id, *_ = await _one_booking(sessions, ids)
        before = await _reservations(sessions, patient_id)
        await say(sessions, uid, *notice)
        with patch("app.api.line._compose_autopilot_reply", with_facts):
            sent, _ = await say(sessions, uid, text, parse)
        kept = await _saved(sessions, uid)
        asked, _ = await say(sessions, uid, "15時にしてください", {**CHANGE, "time": "15:00"})
        saved = await _saved(sessions, uid)
        after = await _reservations(sessions, patient_id)

    assert answered == [category] and "予約ボードの事実です。" in sent[0]["text"], _text(sent)
    assert "お気をつけて" not in _text(sent) and "番号" not in _text(sent), _text(sent)
    assert kept["draft"].get("autopilot_change_opened_by") == "late_notice" and kept["failures"] == 0
    assert _labels(asked) == YES_NO and _pending(saved)[0] == "15:00" and _unmoved(before, after)


@pytest.mark.parametrize("text, category", [
    # 「〜ています」の「います」を、人がいるかの質問と読まない。「〜てます」と同じ答えになる
    ("何時までやっていますか？", "business_hours"),
    ("今日やっていますか？", "business_hours"),
    ("土曜日も営業していますか？", "business_hours"),
    ("明日は開いていますか？", "business_hours"),
    ("明日空いていますか？", "availability"),
    ("もう埋まっていますか？", "availability"),
    ("時田先生は明日空いていますか？", "availability"),
    # 人がいるか・来ているかの質問は、今までどおり
    ("時田先生はいますか？", "practitioner_schedule"),
    ("時田先生っていますか？", "practitioner_schedule"),
    ("明日は時田さんいますか？", "practitioner_schedule"),
    ("時田先生は来ていますか？", "practitioner_schedule"),
    ("女性の先生はいますか？", "practitioner_schedule"),
])
def test_the_polite_form_of_open_or_free_is_not_about_a_person(text, category):
    assert classify_question(text) == category
