"""LINE自動予約：「空いたら教えて」「キャンセルが出たら連絡ください」「キャンセル待ちできますか」（正解 CD59・I3・A10・D10）。

- 空き待ちは受けていないことを伝える。あとから連絡するとは約束しない
- 日が分かっていれば、その日の近い空きを出す。分からなければ日時を聞く
- ほかの人のキャンセルを待つ話なので、今ある予約の取消（正解 G1）に入らない。予約がある人も無い人も同じ
見るのは、予約表・会話の状態・ボタン・送った文。AI が「キャンセル」の語から取消と読んだときも同じ結果になること。
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from unittest.mock import patch

import pytest

from app.api import line
from app.services.opening_notice_request import read_opening_notice_request
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _text
from tests.test_line_change_cancel_real_db import (
    YES,
    _book,
    _buttons,
    _day,
    _patient,
    _reservation,
    _state,
    clinic,
    send,
    tap,
)
from tests.test_line_hotpepper_booking_guidance_real_db import _assert_guided, _hp, _reservations_of, _wish

NOT_ACCEPTED = "空き待ちの受付はしておりません"
# 「空いたらご連絡します」という約束（どの言い方でも、院がこの人へ知らせると読める文）
_PROMISE = re.compile(
    r"(?:連絡|知らせ)(?:を)?(?:いた|致|差し上げ|さしあげ|し)(?:し|ます|て)|(?:たら|次第)[^。\n]*案内(?:いたし|し)ます|お待ちください"
)

WAITING = [
    ("明日の15時にキャンセルが出たら連絡してください", "明日の15時"),
    ("明日の15時が空いたら教えてください", "明日の15時"),
    ("明日の15時、キャンセル待ちできますか？", "明日の15時"),
    ("１５時があいたら教えてもらえますか", "15時"),
    ("空いたら教えて", ""),
    ("キャンセルが出たら連絡ください", ""),
    ("キャンセル待ちできますか", ""),
    ("空き待ちはできますか？", ""),
    ("もし明日の15時に空きが出るようでしたらご連絡いただけますか", "明日の15時"),
    ("明日の午後、空きが出次第お知らせいただきたいです", "明日の午後"),
    ("見本 時田先生の枠が空いたらLINEもらえますか？", "見本 時田先生"),
    ("もしキャンセルが出たら、お手数ですが連絡ください", ""),
    ("どなたかキャンセルになった方がいれば教えてください", ""),
    ("12/28の10時にキャンセルが入りましたら教えていただけると嬉しいです", "12/28の10時"),
    ("明日の予約をキャンセルしたいです。土曜日に空きが出たら教えてください", "明日の予約をキャンセルしたいです。土曜日"),
    ("空いたら教えてください。明日の15時です", "明日の15時です"),
    ("キャンセルが出たら明日の15時に変更したいです", "明日の15時に変更したいです"),
]


@pytest.mark.parametrize("words, rest", WAITING)
def test_asking_to_be_told_when_a_slot_opens(words, rest):
    assert read_opening_notice_request(words) == rest


@pytest.mark.parametrize(
    "words",
    [
        # 今の空きの質問
        "明日の15時、空いてたら教えてください",
        "明日空いていたら予約したいです",
        "空きがあれば教えてください",
        "明日の午後に空きがあったら教えてください",
        "空いている時間を教えてください",
        # 自分の予約の取消の話
        "明日の予約をキャンセルしたいです",
        "両方キャンセルで",
        "キャンセルはいつまでにすればいいですか？",
        "キャンセルする場合は連絡すればいいですか",
        "予約をキャンセルした場合は電話が必要ですか",
        "キャンセル料はかかりますか？",
        "もしキャンセルがあれば前日までに連絡します",
        "キャンセルできたら教えてください",
        # 自分の都合
        "仕事の予定が空いたらまた連絡します",
        "時間が空いたら連絡しますね",
        "年があけたら予約したいです",
        "キャンセル待ちではなく普通に予約したいです",
        "明日の15時の枠、できれば取りたいです",
        "",
        None,
    ],
)
def test_other_messages_are_not_an_opening_request(words):
    assert read_opening_notice_request(words) is None


def _assert_told(sent: list[dict]) -> str:
    text = _text(sent)
    assert text.count(NOT_ACCEPTED) == 1, text
    assert not _PROMISE.search(text), text
    return text


async def _fill(sessions, ids, day: date, start: str) -> None:
    for name in ("tokita", "ueda"):
        await _book(sessions, None, ids[name], day, start)


def _offers(sent: list[dict], day: date) -> bool:
    """候補を出していて（番号つきの文とボタン）、どれもその日の空きか。"""
    days = re.findall(r"^\d\. (\d+/\d+)\(", _text(sent), re.MULTILINE)
    buttons = [b for b in _buttons(sent) if "action=pick" in b.get("data", "")]
    return bool(days) and len(buttons) == len(days) and set(days) == {f"{day.month}/{day.day}"}


def _no_cancel_left(state: dict) -> bool:
    return "cancel" not in state["mode"] and not [k for k, v in state["draft"].items() if "cancel" in k and v]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", ["cancel", "question", "other", "new"])
@pytest.mark.parametrize(
    "words",
    ["明日の15時にキャンセルが出たら連絡してください", "明日の15時が空いたら教えてください", "明日の15時、キャンセル待ちできますか？"],
)
async def test_a_full_time_is_answered_with_near_openings(words, read_as):
    async with clinic() as (sessions, ids):
        day, own_day = _day(1), _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], own_day, "10:00")
        await _fill(sessions, ids, day, "15:00")
        parse = _wish(read_as, day, "15:00", needs_human=read_as == "other", has_reservation_intent=read_as == "new")
        sent = await send(sessions, uid, words, parse)
        state = await _state(sessions, uid)
        assert _no_cancel_left(state), state
        assert (await _reservation(sessions, own)).status == "CONFIRMED"
        await send(sessions, uid, "じゃあ明日の17時に、もう1件予約をお願いします", _wish("new", day, "17:00"))
        await send(sessions, uid, "はい", YES)
        booked = await _reservations_of(sessions, patient_id)
    text = _assert_told(sent)
    assert "15:00" in text and "よろしいですか" not in text and "キャンセルして" not in text, text
    assert _offers(sent, day), _text(sent)
    assert [(r.start_time.astimezone(JST).strftime("%H:%M"), r.status) for r in booked] == [
        ("10:00", "CONFIRMED"),
        ("17:00", "CONFIRMED"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("has_booking", [True, False])
async def test_without_a_day_the_day_and_time_are_asked(has_booking):
    async with clinic() as (sessions, ids):
        day = _day(1)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "10:00") if has_booking else None
        sent = await send(sessions, uid, "キャンセルが出たら連絡ください", _wish("cancel", needs_human=True))
        state = await _state(sessions, uid)
        after = await send(sessions, uid, "明日の17時", _wish("new", day, "17:00"))
        if own:
            assert (await _reservation(sessions, own)).status == "CONFIRMED"
    text = _assert_told(sent)
    assert "日時" in text and "お電話" not in text, text
    assert state["mode"] == "waiting_datetime" and _no_cancel_left(state), state
    assert _text(after) and NOT_ACCEPTED not in _text(after)


@pytest.mark.asyncio
async def test_the_wished_minutes_are_kept_while_the_day_is_asked():
    """「30分で空いたら」：日時を聞いたあとも、言われた分数で取る。"""
    async with clinic() as (sessions, ids):
        day = _day(1)
        uid, patient_id = await _patient(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(9), "10:00")
        sent = await send(sessions, uid, "30分で空いたら教えてください", _wish("question", duration_minutes=30))
        await send(sessions, uid, "明日の15時", _wish("new", day, "15:00"))
        await send(sessions, uid, "はい", YES)
        booked = await _reservations_of(sessions, patient_id)
    assert "日" in _assert_told(sent)
    assert sorted(r.end_time - r.start_time for r in booked) == [timedelta(minutes=30), timedelta(minutes=60)]


@pytest.mark.asyncio
async def test_someone_without_any_booking_gets_near_openings_too():
    async with clinic() as (sessions, ids):
        day = _day(1)
        uid, _patient_id = await _patient(sessions)
        await _fill(sessions, ids, day, "15:00")
        sent = await send(sessions, uid, "明日の15時にキャンセルが出たら連絡ください", _wish("cancel", day, "15:00"))
        state = await _state(sessions, uid)
    text = _assert_told(sent)
    assert "見つかりませんでした" not in text, text  # 取消の依頼（予約が無い）として答えない
    assert _offers(sent, day), text
    assert _no_cancel_left(state), state


@pytest.mark.asyncio
async def test_a_day_without_a_time_offers_that_day():
    async with clinic() as (sessions, ids):
        day = _day(3)
        uid, patient_id = await _patient(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(9), "10:00")
        said = f"{day.month}/{day.day}"
        sent = await send(sessions, uid, f"{said}に空きが出たら教えてください", _wish("question", day))
    _assert_told(sent)
    assert _offers(sent, day), _text(sent)


@pytest.mark.asyncio
async def test_an_open_time_can_be_taken_at_once():
    """待っていた時刻が空いていれば、その時刻をそのまま取れる。"""
    async with clinic() as (sessions, ids):
        day = _day(1)
        uid, patient_id = await _patient(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(9), "10:00")
        sent = await send(sessions, uid, "明日の15時が空いたら教えてください", _wish("other", day, "15:00"))
        await send(sessions, uid, "はい", YES)
        booked = await _reservations_of(sessions, patient_id)
    assert "15:00" in _assert_told(sent)
    assert len(booked) == 2, _text(sent)


@pytest.mark.asyncio
async def test_while_confirming_a_cancellation_the_question_is_shown_again():
    """取消の確認の途中の「キャンセル待ちできますか」は はい ではない。答えて、同じ確認を出し直す（正解 Q27）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(5), "10:00")
        await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
        sent = await send(sessions, uid, "キャンセル待ちできますか？", {**_wish("cancel"), "polarity": "affirmative"})
        middle = (await _reservation(sessions, own)).status
        await tap(sessions, uid, next(b["data"] for b in _buttons(sent) if b.get("label") == "はい"))
        after = (await _reservation(sessions, own)).status
    _assert_told(sent)
    assert middle == "CONFIRMED" and after == "CANCELLED"


@pytest.mark.asyncio
async def test_a_wished_time_while_confirming_a_cancellation_leaves_the_booking():
    """取消の確認の途中で「明日の15時が空いたら」。取消はせずに、その日の近い空きを出す（正解 Q01・CD59）。"""
    async with clinic() as (sessions, ids):
        day = _day(1)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(5), "10:00")
        await _fill(sessions, ids, day, "15:00")
        asked = await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
        sent = await send(sessions, uid, "明日の15時にキャンセルが出たら教えてください", _wish("cancel", day, "15:00"))
        state = await _state(sessions, uid)
        await tap(sessions, uid, next(b["data"] for b in _buttons(asked) if b.get("label") == "はい"))
        assert (await _reservation(sessions, own)).status == "CONFIRMED"
    text = _assert_told(sent)
    assert "キャンセルはいたしません" in text, text
    assert _offers(sent, day) and _no_cancel_left(state), text


@pytest.mark.asyncio
async def test_while_changing_a_booking_near_openings_for_the_change_are_offered():
    async with clinic() as (sessions, ids):
        day = _day(1)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(5), "10:00")
        await _fill(sessions, ids, day, "15:00")
        await send(sessions, uid, "予約の日時を変更したいです", _wish("change"))
        await tap(sessions, uid, f"action=change_item&item=datetime&reservation_id={own}")
        without_time = await send(sessions, uid, "空いたら教えてもらえますか", _wish("other", needs_human=True))
        kept = await _state(sessions, uid)
        sent = await send(sessions, uid, "明日の15時にキャンセルが出たら連絡ください", _wish("cancel", day, "15:00"))
        state = await _state(sessions, uid)
        found = await _reservation(sessions, own)
    _assert_told(without_time)
    assert kept["mode"] == "autopilot_change_datetime", kept
    assert "15:00" in _assert_told(sent) and _offers(sent, day), _text(sent)
    assert state["mode"].startswith("autopilot_change") and _no_cancel_left(state), state
    assert state["draft"]["autopilot_change_reservation_id"] == own
    assert found.status == "CONFIRMED" and found.start_time.astimezone(JST).hour == 10


@pytest.mark.asyncio
async def test_while_choosing_a_slot_the_same_openings_are_shown_again():
    async with clinic() as (sessions, ids):
        day = _day(1)
        uid, patient_id = await _patient(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(9), "10:00")
        await _fill(sessions, ids, day, "15:00")
        offered = await send(sessions, uid, "明日の15時に予約したいです", _wish("new", day, "15:00"))
        sent = await send(sessions, uid, "15時が空いたら教えてもらえますか？", _wish("question", None, "15:00"))
        again = await send(sessions, uid, "キャンセルが出たら連絡ください", _wish("cancel"))
    assert _offers(offered, day)
    for reply in (sent, again):
        _assert_told(reply)
        assert _offers(reply, day), _text(reply)


@pytest.mark.asyncio
async def test_a_real_cancellation_beside_the_request_is_still_received():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(5), "10:00")
        words = "予約をキャンセルしたいです。ほかの日に空きが出たら教えてください"
        sent = await send(sessions, uid, words, _wish("cancel"))
        await tap(sessions, uid, next(b["data"] for b in _buttons(sent) if b.get("label") == "はい"))
        after = (await _reservation(sessions, own)).status
    assert "キャンセルしてよろしいですか" in _assert_told(sent)
    assert after == "CANCELLED"


@pytest.mark.asyncio
async def test_the_waiting_words_are_not_given_to_the_reader():
    """読み取り（Gemini）には、空き待ちの言い方を除いた残りの文だけを渡す。"""
    given: list[str] = []

    async with clinic() as (sessions, ids):
        day = _day(1)
        uid, patient_id = await _patient(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(9), "10:00")
        real = line._parse_said

        async def spy(text, **kwargs):
            given.append(text)
            return await real(text, **kwargs)

        with patch("app.api.line._parse_said", new=spy):
            await send(sessions, uid, "明日の15時にキャンセルが出たら連絡してください", _wish("new", day, "15:00"))
    assert given == ["明日の15時"]


@pytest.mark.asyncio
async def test_a_change_wish_with_only_a_hotpepper_booking_is_guided():
    async with clinic() as (sessions, ids):
        day = _day(1)
        uid, patient_id = await _patient(sessions)
        own = await _hp(sessions, patient_id, ids["tokita"], _day(5))
        sent = await send(sessions, uid, "キャンセルが出たら明日の15時に変更したいです", _wish("change", day, "15:00"))
        assert (await _reservation(sessions, own)).status == "CONFIRMED"
    _assert_told(sent)
    _assert_guided(sent)
