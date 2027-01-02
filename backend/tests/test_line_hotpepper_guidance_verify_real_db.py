"""LINE自動予約：ホットペッパーの予約の案内・「両方キャンセル」・空き待ちの、まぎらわしい言い方を固定する。
本物の PostgreSQL と実際のメッセージ処理を使う（正解 F14・Q04・Q31・Q35・X1・CD59・CD62・CD63）。

- 2件まとめての取消の確認へ、その一部だけを言う返事が来たら、言われた分だけで確認し直す。決まらなければ一覧で選んでもらう。
  2件とも取り消してしまうと元に戻せない
- 「全部」「どちらも」の語があっても、取り消さない・数を尋ねる・一部だけの文は「まとめて取消」と読まない
- 動かす先の日時が、たまたまホットペッパーの予約と同じでも、LINE の予約の変更を止めない
- 空き待ちの依頼を、今ある予約の取消と取り違えない。逆に、空き待ちではない文へ断りを付けない
"""
from __future__ import annotations

from datetime import date, datetime

import pytest
from sqlalchemy import update

from app.models.reservation import Reservation
from app.services.cancel_scope_words import names_another, names_only_some, read_scope, says_all
from app.services.opening_notice_request import OPENING_NOTICE_NOT_ACCEPTED, read_opening_notice_request
from tests.test_line_change_buttons_real_db import _reservations_of, _setup, _text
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
from tests.test_line_hotpepper_booking_guidance_real_db import (
    GUIDE,
    NO,
    _assert_guided,
    _assert_nothing_pending,
    _hp,
    _mixed,
    _notices,
    _said,
    _when,
    _wish,
)

ASKS_TO_CANCEL = "キャンセルしてよろしいですか"
QUESTION = {"intent": "question", "has_reservation_intent": False}
OTHER = {"intent": "other", "has_reservation_intent": False}


async def _two(sessions, ids):
    """LINE の予約が2件ある人（先の日の10:00・あとの日の15:00）。"""
    await _setup(sessions)
    first, second = sorted((_day(5), _day(8)))
    uid, patient_id = await _patient(sessions)
    one = await _book(sessions, patient_id, ids["tokita"], first, "10:00")
    two = await _book(sessions, patient_id, ids["ueda"], second, "15:00")
    return uid, first, second, one, two


async def _statuses(sessions, *reservation_ids: int) -> list[str]:
    return [(await _reservation(sessions, rid)).status for rid in reservation_ids]


def _stamp(day, start: str) -> str:
    return f"{day:%Y/%m/%d} {start}"


# ─── どの予約までを指しているかの読み取り（言葉だけ・DB は使わない） ───


def _read(words: str):
    from app.api.line import _cancels_this_part, _keeps_this_part

    starts = {1: datetime(2026, 12, 29, 10, 0), 2: datetime(2027, 1, 8, 15, 0)}
    return read_scope(words, starts, today=date(2026, 12, 24), keeps=_keeps_this_part, cancels=_cancels_this_part)


@pytest.mark.parametrize(
    "words, cancel, keep",
    [
        ("はい、12/29だけで", {1}, set()),
        ("12/29も1/8もキャンセルで", {1, 2}, set()),
        ("12/29と1/8だけキャンセルで", {1, 2}, set()),
        ("12/29の10時と1/8の15時だけキャンセルで", {1, 2}, set()),
        ("12/29と1/8はキャンセルで", {1, 2}, set()),
        ("1/8は行けるので、12/29をキャンセルで", {1}, {2}),
        ("12/29はキャンセル、1/8は行きます", {1}, {2}),
        ("1/8じゃなくて12/29です", {1}, {2}),
        ("12/29は行けません", {1}, set()),
        ("1/8は行けます", set(), {2}),
        ("1/8はキャンセルしないで", set(), {2}),
        ("1/8以外キャンセルで", set(), {2}),
        ("行けるのは1/8です", set(), {2}),
        ("行けないのは12/29だけです", {1}, set()),
        ("はい、12/29と1/8は入院なので", {1, 2}, set()),
        ("12/29は間違えて取ったのでキャンセルで", {1}, set()),
        ("８日だけキャンセルして", {2}, set()),
        ("15:00の方をお願いします", {2}, set()),
        ("明日の予約を取り消して", set(), set()),
        # 日時があっても、予約を指していない
        ("はい、15時までに連絡します", set(), set()),
        ("はい、15時から仕事が入ったので", set(), set()),
        ("1/10の15時に新しくお願いします", set(), set()),
        ("はい、8日間入院するので", set(), set()),
    ],
)
def test_the_named_bookings_are_split_into_cancel_and_keep(words, cancel, keep):
    said = _read(words)
    assert (set(said.cancel), set(said.keep), said.unsettled) == (cancel, keep, False)


@pytest.mark.parametrize("words", ["12/29の15時の予約をキャンセルで", "12/29と1/8のうち12/29だけ", "1/8は行きますがキャンセルで"])
def test_words_that_contradict_the_bookings_are_not_settled(words):
    assert _read(words).unsettled


@pytest.mark.parametrize(
    "words, unclear",
    [
        ("1/8は保留で", {2}),
        ("12/29は間に合いそうです", {1}),
        ("はい。1/8はまた別途連絡します", {2}),
        ("はい、1/8はお願いします", {2}),
        ("はい、12/29と1/8は入院なので", {1, 2}),
    ],
)
def test_neither_cancel_nor_keep_is_left_undecided(words, unclear):
    """取り消すとも残すとも言っていない予約には、印を付ける。取り消すと決めてかかると、逆のことを聞いてしまう。"""
    said = _read(words)
    assert (set(said.unclear), set(said.cancel), set(said.keep)) == (unclear, unclear, set())


def test_two_bookings_on_the_same_day_are_not_two_named_bookings():
    starts = {1: datetime(2026, 12, 29, 10, 0), 2: datetime(2026, 12, 29, 15, 0)}
    said = read_scope(
        "12/29の予約をキャンセル", starts, today=date(2026, 12, 24), keeps=lambda _: False, cancels=lambda _: True
    )
    assert said.several and said.cancel == {1, 2}


@pytest.mark.parametrize(
    "words, every, some, another",
    [
        ("両方キャンセルで", True, False, False),
        ("2件ともお願いします", True, False, False),
        ("全部で何件ありますか", False, False, False),
        ("全部じゃなくて1件だけ", False, True, False),
        ("片方だけキャンセルで", False, True, False),
        ("早い方をキャンセルで", False, True, True),
        ("もう1件の方をキャンセルで", False, True, True),
        ("整体の方をキャンセルで", False, True, False),
        ("この2件だけお願いします", False, False, False),
        # 「はい」のうしろの、範囲とは関係の無い言葉
        ("はい、キャンセルだけお願いします", False, False, False),
        ("はい、キャンセルの方でお願いします", False, False, False),
        ("はい、早い方がいいので", False, False, False),
        ("はい、次の予約はまた連絡します", False, False, False),
        ("はい、先の予定が分からないので", False, False, False),
        ("以上の予約をキャンセルでお願いします", False, False, False),
    ],
)
def test_words_for_all_some_and_another(words, every, some, another):
    assert (says_all(words), names_only_some(words, 2), names_another(words)) == (every, some, another)


# ─── 2件まとめての確認の途中で、一部だけを言われた（Q04・Q35・X1） ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse, said",
    [
        ("{a}だけキャンセルで", {"intent": "cancel"}, "a"),
        ("やっぱり{b}だけキャンセルでお願いします", {"intent": "cancel"}, "b"),
        ("はい、{a}だけキャンセルで", YES, "a"),
        ("10時の方だけキャンセルでお願いします", {"intent": "cancel", "time": "10:00"}, "a"),
        ("いいえ、{a}だけです", NO, "a"),
        ("{b}は行きます", OTHER, "b_kept"),
        ("はい、でも{b}は残してください", YES, "b_kept"),
        ("はい、{b}以外でお願いします", YES, "b_kept"),
        ("{a}はキャンセルで、{b}はそのままでお願いします", {"intent": "cancel"}, "both"),
        ("{a}だけキャンセルできますか？", QUESTION, "a"),
    ],
)
@pytest.mark.parametrize("ai_read_the_date", [True, False])
async def test_naming_one_of_both_asks_only_about_that_one(words, parse, said, ai_read_the_date):
    """AI が日付を読み落としても、文に日付があるので、2件とも取り消さない。"""
    keeps_first = said == "b"
    async with clinic() as (sessions, ids):
        uid, first, second, one, two = await _two(sessions, ids)
        await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        parsed = dict(parse)
        if ai_read_the_date and "time" not in parsed:
            parsed["date"] = (first if said in {"a", "both"} else second).isoformat()
        sent = await send(sessions, uid, words.format(a=_said(first), b=_said(second)), parsed)
        assert await _statuses(sessions, one, two) == ["CONFIRMED", "CONFIRMED"], _text(sent)
        text = _text(sent)
        asked, left = (_stamp(second, "15:00"), _stamp(first, "10:00")) if keeps_first else (
            _stamp(first, "10:00"),
            _stamp(second, "15:00"),
        )
        assert ASKS_TO_CANCEL in text and asked in text and left not in text, text
        done = _text(await send(sessions, uid, "はい", YES))
        assert await _statuses(sessions, one, two) == (
            ["CONFIRMED", "CANCELLED"] if keeps_first else ["CANCELLED", "CONFIRMED"]
        ), done
        assert len(await _notices(sessions, "reservation_cancelled")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse",
    [
        ("やっぱり1件だけキャンセルしたいです", _wish("cancel", polarity="affirmative")),
        ("はい、1件だけお願いします", YES),
        ("片方だけキャンセルで", _wish("cancel")),
        ("どちらか1つだけキャンセルでお願いします", _wish("cancel")),
        ("1件目をキャンセルでお願いします", _wish("cancel")),
        ("最初の予約をキャンセルで", _wish("cancel")),
        ("早い方をキャンセルで", _wish("cancel")),
        ("上田先生の予約をキャンセルで", _wish("cancel")),
        ("両方じゃなくて1件だけキャンセルで", _wish("cancel")),
        # 取り消すとも残すとも決まらない。1/8 だけを取り消す確認にすると、逆のことを聞いてしまう
        ("{b}は保留で", OTHER),
        ("{a}は間に合いそうです", OTHER),
        ("はい。{b}はまた別途連絡します", YES),
    ],
)
async def test_only_one_of_both_without_saying_which_shows_the_list(words, parse):
    async with clinic() as (sessions, ids):
        uid, first, _second, one, two = await _two(sessions, ids)
        await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        sent = await send(sessions, uid, words.format(a=_said(first), b=_said(_second)), parse)
        assert await _statuses(sessions, one, two) == ["CONFIRMED", "CONFIRMED"], _text(sent)
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_select", _text(sent)
        assert len(_buttons(sent)) == 2
        picked = await send(sessions, uid, "10時の方です", _wish("other", at="10:00"))
        assert _stamp(first, "10:00") in _text(picked) and "15:00" not in _text(picked)
        await send(sessions, uid, "はい", YES)
        assert await _statuses(sessions, one, two) == ["CANCELLED", "CONFIRMED"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse",
    [
        ("はい、両方お願いします", YES),
        ("はい、2件ともキャンセルでお願いします", _wish("cancel", polarity="affirmative")),
        ("はい、{a}と{b}どちらもお願いします", YES),
        ("{a}と{b}をキャンセルでお願いします", _wish("cancel")),
        ("はい、キャンセルだけお願いします", _wish("cancel", polarity="affirmative")),
        ("この2件だけキャンセルでお願いします", _wish("cancel")),
        ("はい、お願いします", YES),
        ("はい、次の予約はまた連絡します", YES),
        ("はい、上田先生にもよろしくお伝えください", YES),
        ("はい、他の予約と被ってしまったので", YES),
    ],
)
async def test_yes_to_both_still_cancels_both(words, parse):
    """一部だけの言い方を見分けても、2件ともへの「はい」はそのまま通る。"""
    async with clinic() as (sessions, ids):
        uid, first, second, one, two = await _two(sessions, ids)
        await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        sent = await send(sessions, uid, words.format(a=_said(first), b=_said(second)), parse)
        assert await _statuses(sessions, one, two) == ["CANCELLED", "CANCELLED"], _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("ai_read_the_date", [True, False])
async def test_naming_the_other_booking_does_not_cancel_the_one_shown(ai_read_the_date):
    """1件の確認の途中で別の予約を言われたら、その予約で確認し直す。AI が日付を読み落としても同じ。"""
    async with clinic() as (sessions, ids):
        uid, first, second, one, two = await _two(sessions, ids)
        await tap(sessions, uid, f"action=cancel_select&reservation_id={one}")
        parsed = _wish("cancel", second if ai_read_the_date else None)
        text = _text(await send(sessions, uid, f"{_said(second)}の方をキャンセルで", parsed))
        assert await _statuses(sessions, one, two) == ["CONFIRMED", "CONFIRMED"], text
    assert _stamp(second, "15:00") in text and _stamp(first, "10:00") not in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["やっぱり2件目をキャンセルで", "やっぱり遅い方をキャンセルで", "もう1件の方をキャンセルで"])
async def test_another_one_without_a_date_does_not_cancel_the_one_shown(words):
    async with clinic() as (sessions, ids):
        uid, _first, _second, one, two = await _two(sessions, ids)
        await tap(sessions, uid, f"action=cancel_select&reservation_id={one}")
        sent = await send(sessions, uid, words, _wish("cancel"))
        assert await _statuses(sessions, one, two) == ["CONFIRMED", "CONFIRMED"], _text(sent)
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_select", _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["1件だけキャンセルでお願いします", "この予約だけキャンセルで", "10時の方だけキャンセルで"])
async def test_only_this_one_is_yes_when_one_is_shown(words):
    async with clinic() as (sessions, ids):
        uid, _first, _second, one, two = await _two(sessions, ids)
        await tap(sessions, uid, f"action=cancel_select&reservation_id={one}")
        sent = await send(sessions, uid, words, _wish("cancel"))
        assert await _statuses(sessions, one, two) == ["CANCELLED", "CONFIRMED"], _text(sent)


@pytest.mark.asyncio
async def test_an_old_yes_after_going_back_to_the_list_cancels_nothing():
    """一覧に戻したあと、前の確認の［はい］を押されても、2件とも取り消さない。"""
    async with clinic() as (sessions, ids):
        uid, first, _second, one, two = await _two(sessions, ids)
        asked = await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        old_yes = next(b["data"] for b in _buttons(asked) if b.get("label") == "はい")
        await send(sessions, uid, "片方だけキャンセルで", _wish("cancel"))
        for _ in range(2):
            sent = await tap(sessions, uid, old_yes)
            assert _text(sent), "返事が無い"
            assert await _statuses(sessions, one, two) == ["CONFIRMED", "CONFIRMED"], _text(sent)
        # そのあとも、言えば進む
        assert _stamp(first, "10:00") in _text(await send(sessions, uid, f"{_said(first)}をキャンセルで", _wish("cancel", first)))
        await send(sessions, uid, "はい", YES)
        assert await _statuses(sessions, one, two) == ["CANCELLED", "CONFIRMED"]


@pytest.mark.asyncio
async def test_an_old_yes_after_narrowing_down_asks_again():
    """1件にしぼって確認し直したあと、前の2件の確認の［はい］を押されても、2件とも取り消さない。"""
    async with clinic() as (sessions, ids):
        uid, first, _second, one, two = await _two(sessions, ids)
        asked = await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        old_yes = next(b["data"] for b in _buttons(asked) if b.get("label") == "はい")
        await send(sessions, uid, f"{_said(first)}だけで", _wish("other", first))
        sent = await tap(sessions, uid, old_yes)
        assert (await _statuses(sessions, one, two))[1] == "CONFIRMED", _text(sent)
        assert _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["{a}と{b}をキャンセルしたいです", "{a}と{b}だけキャンセルでお願いします"])
@pytest.mark.parametrize("ai_read_the_date", [True, False])
async def test_two_dates_of_three_ask_about_the_two(words, ai_read_the_date):
    """「両方」と言わずに日付を2つ言われた。3件目には触れず、2件を1回で確認する。"""
    async with clinic() as (sessions, ids):
        uid, first, second, one, two = await _two(sessions, ids)
        patient_id = (await _reservation(sessions, one)).patient_id
        three = await _book(sessions, patient_id, ids["tokita"], _day(11), "16:00")
        parsed = _wish("cancel", first if ai_read_the_date else None)
        text = _text(await send(sessions, uid, words.format(a=_said(first), b=_said(second)), parsed))
        assert "10:00" in text and "15:00" in text and "16:00" not in text and ASKS_TO_CANCEL in text, text
        await send(sessions, uid, "はい", YES)
        assert await _statuses(sessions, one, two, three) == ["CANCELLED", "CANCELLED", "CONFIRMED"]


@pytest.mark.asyncio
async def test_two_bookings_on_the_named_day_show_the_list():
    """言われた日に予約が2件ある。どちらか分からないので、2件まとめての確認にしない。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        day = _day(5)
        uid, patient_id = await _patient(sessions)
        one = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        two = await _book(sessions, patient_id, ids["ueda"], day, "15:00")
        sent = await send(sessions, uid, f"{_said(day)}の予約をキャンセルしたいです", _wish("cancel", day))
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_select", _text(sent)
        assert await _statuses(sessions, one, two) == ["CONFIRMED", "CONFIRMED"]
    assert len(_buttons(sent)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words",
    [
        "はい、もう1件はそのままで",
        "はい、もう1件の方は行きます",
        "はい、次の予約は行きます",
        "はい、{b}は行きます",
        "はい、{b}の予約はそのままでお願いします",
        "はい、{b}に伺います",
    ],
)
async def test_keeping_the_other_booking_asks_again_about_the_one_shown(words):
    """「はい、1/8は行きます」。残したい 1/8 を取り消す確認・変更・新しい予約の話にしない。"""
    async with clinic() as (sessions, ids):
        uid, first, second, one, two = await _two(sessions, ids)
        await tap(sessions, uid, f"action=cancel_select&reservation_id={one}")
        parsed = {**YES, **({"date": second.isoformat()} if "{b}" in words else {})}
        text = _text(await send(sessions, uid, words.format(b=_said(second)), parsed))
        assert ASKS_TO_CANCEL in text and _stamp(first, "10:00") in text and _stamp(second, "15:00") not in text, text
        await send(sessions, uid, "はい", YES)
        assert await _statuses(sessions, one, two) == ["CANCELLED", "CONFIRMED"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words", ["はい、他の予約と被ったので", "はい、病院の予約と重なったので", "はい、後の予定が詰まってるので", "はい、また次の時に"]
)
async def test_a_reason_about_another_appointment_is_still_yes(words):
    async with clinic() as (sessions, ids):
        uid, _first, _second, one, two = await _two(sessions, ids)
        await tap(sessions, uid, f"action=cancel_select&reservation_id={one}")
        sent = await send(sessions, uid, words, YES)
        assert await _statuses(sessions, one, two) == ["CANCELLED", "CONFIRMED"], _text(sent)


# ─── 「全部」「どちらも」があっても、まとめて取り消す話ではない文（Q04・X1） ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words",
    [
        "全部じゃなくて1件だけキャンセルしたいです",
        "両方ではなくて片方だけキャンセルしたいです",
        "全部ではなく1件だけキャンセルしたい",
        "どちらもキャンセルではなく、10時の方だけお願いします",
    ],
)
async def test_not_all_but_one_shows_the_list(words):
    async with clinic() as (sessions, ids):
        uid, *_rest = await _two(sessions, ids)
        sent = await send(sessions, uid, words, _wish("cancel"))
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_select", _text(sent)
    assert len(_buttons(sent)) == 2 and ASKS_TO_CANCEL not in _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse",
    [
        ("やっぱり両方とも行きます", OTHER),
        ("両方とも行けます", OTHER),
        ("やっぱり全部行けることになりました", OTHER),
        ("どちらもそのままで", OTHER),
        ("どちらも残してください", OTHER),
        ("どちらもキャンセルしません", NO),
    ],
)
async def test_keeping_all_ends_the_procedure(words, parse):
    """一覧の途中の「両方とも行きます」に、2件まとめての取消の確認を出さない。"""
    async with clinic() as (sessions, ids):
        uid, _first, _second, one, two = await _two(sessions, ids)
        await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
        sent = await send(sessions, uid, words, parse)
        text = _text(sent)
        assert await _statuses(sessions, one, two) == ["CONFIRMED", "CONFIRMED"], text
        await _assert_nothing_pending(sessions, uid)
    assert ASKS_TO_CANCEL not in text and "残って" in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["予約は全部で何件ありますか", "全部でいくつ予約していますか？"])
@pytest.mark.parametrize("on", ["list", "one"])
async def test_asking_how_many_in_all_is_not_cancelling_all(words, on):
    async with clinic() as (sessions, ids):
        uid, _first, _second, one, two = await _two(sessions, ids)
        if on == "list":
            await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
        else:
            await tap(sessions, uid, f"action=cancel_select&reservation_id={one}")
        text = _text(await send(sessions, uid, words, QUESTION))
        assert await _statuses(sessions, one, two) == ["CONFIRMED", "CONFIRMED"]
    assert "まとめて" not in text, text


@pytest.mark.asyncio
async def test_a_booking_made_twice_by_mistake_can_still_be_cancelled_at_once():
    """「間違えて」は取消の確認では残す言い方だが、両方の取消を言い切っていれば、まとめて確認する。"""
    async with clinic() as (sessions, ids):
        uid, *_rest = await _two(sessions, ids)
        await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
        sent = await send(sessions, uid, "間違えて取ったので両方キャンセルでお願いします", _wish("cancel"))
    assert "2件のご予約をまとめて" in _text(sent)


# ─── ホットペッパーの予約と LINE の予約がある人（CD62・X1） ───


@pytest.mark.asyncio
async def test_all_including_the_hotpepper_one_does_not_drop_the_line_booking():
    """「10時（ホットペッパー）のも含めて全部キャンセル」に、案内だけを返して終えない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, first, _second, own_hp, own_line = await _mixed(sessions, ids)
        sent = await send(
            sessions, uid, f"{_said(first)}のも含めて全部キャンセルしてください", _wish("cancel", first)
        )
        state = await _state(sessions, uid)
        assert await _statuses(sessions, own_hp, own_line) == ["CONFIRMED", "CONFIRMED"]
    assert state["mode"] in line_cancel_modes(), (state, _text(sent))
    assert "15:00" in _text(sent)


def line_cancel_modes() -> set[str]:
    from app.api import line

    return set(line._CANCEL_MODES)


@pytest.mark.asyncio
async def test_all_except_the_hotpepper_one_asks_about_the_rest():
    async with clinic() as (sessions, ids):
        uid, _patient_id, first, second, own_hp, own_line = await _mixed(sessions, ids)
        sent = await send(sessions, uid, f"{_said(first)}以外は全部キャンセルしてください", _wish("cancel", first))
        text = _text(sent)
        assert ASKS_TO_CANCEL in text and _stamp(second, "15:00") in text and GUIDE not in text, text
        await send(sessions, uid, "はい", YES)
        assert await _statuses(sessions, own_hp, own_line) == ["CONFIRMED", "CANCELLED"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words",
    [
        "{a}と{b}をキャンセルしたいです",
        "{a}は行けるので{b}をキャンセルでお願いします",
        "{b}をキャンセルして{a}は残してください",
    ],
)
async def test_naming_the_line_booking_with_the_hotpepper_one_asks_about_the_line_one(words):
    """AI がホットペッパーの予約の日付だけを読んでも、LINE の予約の取消を落とさない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, first, second, own_hp, own_line = await _mixed(sessions, ids)
        sent = await send(sessions, uid, words.format(a=_said(first), b=_said(second)), _wish("cancel", first))
        text = _text(sent)
        if "と" in words:
            assert GUIDE in text and ASKS_TO_CANCEL in text and _stamp(second, "15:00") in text, text
        else:
            # 日時を1つだけ言われたときは、LINE の予約だけの人と同じく一覧で選んでもらう（Q04）。案内だけで終わらない
            assert GUIDE not in text and len(_buttons(sent)) == 2, text
            text = _text(await send(sessions, uid, f"{_said(second)}です", _wish("other", second)))
            assert ASKS_TO_CANCEL in text and _stamp(second, "15:00") in text, text
        await send(sessions, uid, "はい", YES)
        assert await _statuses(sessions, own_hp, own_line) == ["CONFIRMED", "CANCELLED"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse",
    [
        ("10時からに変更したいです", {"time": "10:00"}),
        ("変更希望です。10時がいいです", {"time": "10:00"}),
        ("変更希望です。{a}がいいです", {"date": "a"}),
        ("予約変更で、{a}は空いてたらお願いします", {"date": "a"}),
    ],
)
async def test_a_destination_equal_to_the_hotpepper_booking_does_not_end_the_change(words, parse):
    """動かす先の日時がホットペッパーの予約と同じだけなら、どの予約の変更かを選んでもらう。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, first, _second, _own_hp, own_line = await _mixed(sessions, ids)
        parsed = {**parse, **({"date": first.isoformat()} if parse.get("date") else {})}
        sent = await send(sessions, uid, words.format(a=_said(first)), {"intent": "change", **parsed})
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_select", _text(sent)
        assert GUIDE not in _text(sent) and len(_buttons(sent)) == 2
        await tap(sessions, uid, f"action=change_select&reservation_id={own_line}")
        assert (await _state(sessions, uid))["mode"] in {"autopilot_change_datetime", "autopilot_change_confirm"}


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["10時の予約を変更したいです", "{a}の予約の時間をずらしたいです", "{a}のほうを変更したいです"])
async def test_naming_the_hotpepper_booking_still_guides_at_once(words):
    async with clinic() as (sessions, ids):
        uid, _patient_id, first, *_rest = await _mixed(sessions, ids)
        parsed = _wish("change", at="10:00") if "10時" in words else _wish("change", first)
        sent = await send(sessions, uid, words.format(a=_said(first)), parsed)
        await _assert_nothing_pending(sessions, uid)
    _assert_guided(sent, _when(first))


# ─── 案内のあとの1通（F14・Q31・CD63） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["15時にしてください", "じゃあ{b}の15時でお願いします"])
async def test_a_destination_right_after_the_change_guidance_tells_the_old_one_stays(words):
    """「変更したい」への案内の直後の日時。新しい予約として受けるが、前の予約が動いたと思わせない。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        day, other = _day(5), _day(6)
        uid, patient_id = await _patient(sessions)
        await _hp(sessions, patient_id, ids["tokita"], day)
        await send(sessions, uid, "予約を変更したいです", _wish("change"))
        parsed = _wish("new", other if "{b}" in words else None, "15:00", has_reservation_intent=True)
        text = _text(await send(sessions, uid, words.format(b=_said(other)), parsed))
        assert f"{_stamp(day, '10:00')}のご予約はそのままで、新しいご予約として承ります" in text, text
        # 確認の「はい」の前に予約は増えない。伝えるのは1回だけ
        assert len(await _reservations_of(sessions, patient_id)) == 1, text
        again = _text(await send(sessions, uid, "やっぱり16時でお願いします", _wish("new", None, "16:00")))
        assert "そのままで" not in again and GUIDE not in again, again


@pytest.mark.asyncio
async def test_saying_new_booking_after_the_change_guidance_needs_no_notice():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _patient(sessions)
        await _hp(sessions, patient_id, ids["tokita"], _day(5))
        await send(sessions, uid, "予約を変更したいです", _wish("change"))
        parsed = _wish("new", _day(6), "15:00", has_reservation_intent=True)
        text = _text(await send(sessions, uid, f"じゃあ新しく{_said(_day(6))}の15時で予約したいです", parsed))
    assert "そのままで" not in text and GUIDE not in text and text


@pytest.mark.asyncio
async def test_a_date_right_after_the_cancel_guidance_is_a_new_booking():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        other = _day(6)
        uid, patient_id = await _patient(sessions)
        await _hp(sessions, patient_id, ids["tokita"], _day(5))
        await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
        sent = await send(
            sessions, uid, f"{_said(other)}の15時でお願いします", _wish("new", other, "15:00", has_reservation_intent=True)
        )
    assert GUIDE not in _text(sent) and _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_words, parse", [
    ("予約を変更したいです", _wish("change")),
    ("予約をキャンセルしたいです", _wish("cancel")),
    ("10分遅れます", _wish("other", needs_human=True)),
])
@pytest.mark.parametrize("words", ["わかりました", "了解です、ありがとうございます", "承知しました。ありがとうございます！"])
async def test_understanding_the_guidance_does_not_start_a_new_booking(first_words, parse, words):
    """案内に「わかりました」と答えた人へ、新しい予約の希望日時を聞かない（返信しなくてもよい＝正誤表 A03）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _patient(sessions)
        await _hp(sessions, patient_id, ids["tokita"], _day(1))
        await send(sessions, uid, first_words, parse)
        sent = await send(sessions, uid, words, OTHER)
        assert (await _state(sessions, uid))["mode"] == "idle"
    text = _text(sent)
    assert "ご希望" not in text and GUIDE not in text, text


# ─── 2件まとめての取消で、1件が確認のあいだに終わっていた（B1・Q35） ───


@pytest.mark.asyncio
async def test_one_of_both_already_finished_does_not_block_the_other():
    """1件だけ取り消せなくても、残りは取り消す。取り消せなかった予約も伝える（黙らない）。"""
    async with clinic() as (sessions, ids):
        uid, first, second, one, two = await _two(sessions, ids)
        await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        async with sessions() as db:
            await db.execute(update(Reservation).where(Reservation.id == one).values(status="COMPLETED"))
            await db.commit()
        text = _text(await send(sessions, uid, "はい", YES))
        assert await _statuses(sessions, one, two) == ["COMPLETED", "CANCELLED"], text
        notices = await _notices(sessions, "reservation_cancelled")
        assert [notice.reservation_id for notice in notices] == [two]
        assert (await _state(sessions, uid))["mode"] == "idle"
    assert "15:00" in text and _stamp(first, "10:00") in text and "お取り消しできませんでした" in text, text


# ─── 空き待ちの依頼の見分け（CD59） ───


@pytest.mark.parametrize(
    "words",
    [
        "キャンセルでたら教えてください",
        "キャンセルでましたら連絡ください",
        "空きでたら教えて",
        "空きがでたら教えてください",
        "アキが出たら教えて",
        "取り消しが出たら教えて",
        "取消が出たら連絡ください",
        "ドタキャンが出たら連絡ください",
        "誰かキャンセルしたら教えてください",
        "誰かがキャンセルになったら連絡ください",
        "どなたかキャンセルされたらお願いします",
        "ほかの方がキャンセルしたら教えてください",
        "他の人のキャンセルが出たら教えて",
    ],
)
def test_other_ways_to_ask_for_an_opening_notice(words):
    assert read_opening_notice_request(words) is not None


@pytest.mark.parametrize(
    "words",
    [
        # 料金・決まりの質問
        "当日キャンセルがあった場合、料金はかかりますか",
        "キャンセルが出た場合の料金は",
        "キャンセルが発生した場合、費用はいくらですか",
        # 自分がする側
        "キャンセルがあれば早めにお知らせします",
        "キャンセルがあれば知らせます",
        "期間が空いたら電話した方がいいですか",
        # 枠の話ではない
        "手が空いたら連絡ください",
        "先生の手が空いたらお電話ください",
        # 断り
        "キャンセル待ちはもう大丈夫です",
        "キャンセル待ちはもういいです",
        # 自分の予約の取消・手続き
        "キャンセルできたら教えてください",
        "キャンセルできましたら連絡ください",
        "取り消しできたら教えてください",
        "予約をキャンセルしたら連絡いりますか",
        "私の予約がキャンセルになったら連絡ください",
        "キャンセルしたいです",
        "予約をキャンセルしたいので教えてください",
        "予約できたら教えてください",
        # 今の空きの質問
        "空いてたら予約したいです",
        "28日空いてたら教えて",
        "空きがあれば教えてください",
    ],
)
def test_messages_that_are_not_asking_for_an_opening_notice(words):
    assert read_opening_notice_request(words) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["キャンセルでたら教えてください", "誰かキャンセルしたら教えてください", "ドタキャンが出たら連絡ください"])
async def test_waiting_for_someone_elses_cancellation_does_not_ask_to_cancel_ones_own(words):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(5), "10:00")
        text = _text(await send(sessions, uid, words, _wish("cancel")))
        assert await _statuses(sessions, own) == ["CONFIRMED"]
        assert (await _state(sessions, uid))["mode"] not in line_cancel_modes()
    assert ASKS_TO_CANCEL not in text and OPENING_NOTICE_NOT_ACCEPTED in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["明日の15時から10分だけ空いたら教えてください", "10分でいいので明日の15時が空いたら教えてください"])
async def test_asking_for_too_short_a_time_does_not_hide_that_no_waiting_list_exists(words):
    """短すぎる時間を最短に直すときの「かしこまりました。」が、空き待ちは受けていないという一言を消さない（CD59）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _patient(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(9), "10:00")
        parsed = {**_wish("other", _day(1), "15:00"), "duration_minutes": 10}
        text = _text(await send(sessions, uid, words, parsed))
    assert OPENING_NOTICE_NOT_ACCEPTED in text, text
    assert text.count("かしこまりました") <= 1, text


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["やっぱり17時に変更したいです", "さっきの予約を17時に変更してください", "すみません、17時に変更できますか"])
async def test_right_after_booking_by_line_the_new_booking_is_the_one_to_change(words):
    """LINE で取った直後の「やっぱり17時に」。前からあるホットペッパーの予約の案内にしない（X1）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _patient(sessions)
        hp = await _hp(sessions, patient_id, ids["tokita"], _day(5))
        await send(sessions, uid, "明日の15時に予約したいです", {**_wish("other", _day(1), "15:00"), "has_reservation_intent": True})
        for _ in range(3):
            if len(await _reservations_of(sessions, patient_id)) == 2:
                break
            await send(sessions, uid, "はい", YES)
        booked = [r for r in await _reservations_of(sessions, patient_id) if r.id != hp]
        assert len(booked) == 1
        asked = await send(sessions, uid, words, _wish("change", time="17:00"))
        text = _text(asked)
        assert GUIDE not in text, text
        # どちらの予約かを選ぶ一覧が出たら（X1）、選んだあとも言った時刻を覚えている（Q31）
        pick = [b["data"] for b in _buttons(asked) if b["data"].endswith(f"reservation_id={booked[0].id}")]
        if pick:
            text = _text(await tap(sessions, uid, pick[0]))
        state = await _state(sessions, uid)
    assert GUIDE not in text and "17:00" in text, text
    assert state["draft"].get("autopilot_change_reservation_id") == booked[0].id, text
