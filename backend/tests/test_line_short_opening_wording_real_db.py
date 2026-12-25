"""短い空き枠しか無い日の案内の言い方と、そのあとの聞き返し（正解 D23・D24）を、本物の PostgreSQL で固定する。

オーナーの判断（2026-12-25）：希望の施術時間が取れない日は、「もう○○時から○分しか空いておりません。申し訳ございません」の
ように、空きの事情を先に伝える。短い施術時間を押しつけているように聞こえる言い方にしない。

2026-12-25 の実機：「もう20分枠以外空いてないってこと？」が20分の希望と読まれ、60分で取れる別の先生の枠まで20分に
縮んだ。「15:40以外の時田先生は？」には、質問に答えずに同じ3つを出し直した。

見るのは返信の文面・ボタン・会話の状態・予約ボード。AI の読み取りは固定する（Gemini は呼ばない）。
「いま」は 2026-12-22(火) 10:15 に固定する。
"""
from __future__ import annotations

from datetime import date, datetime, time

import pytest
from sqlalchemy import select

from app.models.reservation import Reservation
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _get
from tests.test_line_change_cancel_real_db import _buttons, clinic
from tests.test_line_change_shorten_real_db import _change, _ready, _span
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_longest_openings_real_db import (
    DAY,
    NEXT_DAY,
    _busy_day,
    _busy_tokita,
    _nobody_has_an_hour,
    _say_and_accept_the_usual,
    _shown,
    _usual_tokita,
)
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import TODAY, _now, _press_at, _say_at, _start, _state
from tests.test_line_shorten_real_db import _block, _booked, _new

_WED = "12/23(水)"
_THU = "12/24(木)"
_ONLY_1540 = f"{_WED}の時田先生は、もう15:40から20分しか空いておりません。"


def _said(sent) -> str:
    return _text(sent).replace("見本 ", "")


async def _one_gap(sessions, ids, day=DAY) -> None:
    """2026-12-25 の実機の翌日：時田は 15:40〜16:00 だけ、上田は 09:15〜13:00 が空いている。"""
    await _busy_tokita(sessions, ids, day, ("15:40", "16:00"))
    await _block(sessions, ids["ueda"], day, "09:00", "09:15")
    await _block(sessions, ids["ueda"], day, "13:00", "21:00")


async def _offered_on_the_day(sessions, ids):
    """いつもの担当が時田の患者さんに、時田の短い枠と、上田の60分の枠を並べて案内したところ（指名はしていない）。"""
    uid, patient_id, _menus = await _usual_tokita(sessions, ids)
    await _one_gap(sessions, ids)
    sent = await _say_and_accept_the_usual(
        sessions, uid, "明日、予約を取りたいです", _new(None, day=DAY, practitioner=None)
    )
    return uid, patient_id, sent


async def _cancel_block(sessions, practitioner_id: int, day: date, start: str) -> None:
    """埋めておいた予約を1つ取り消す（ほかの患者さんのキャンセル）。"""
    begin = datetime.combine(day, time.fromisoformat(start), tzinfo=JST)
    mine = select(Reservation).where(Reservation.practitioner_id == practitioner_id, Reservation.start_time == begin)
    async with sessions() as db:
        (await db.execute(mine)).scalars().one().status = "CANCELLED"
        await db.commit()


# ─── D23：案内の言い方 ───


@pytest.mark.asyncio
async def test_the_only_opening_is_told_as_the_circumstances_with_an_apology():
    async with clinic() as (sessions, ids):
        uid, _patient_id, sent = await _offered_on_the_day(sessions, ids)
        state = await _state(sessions, uid)

    text = _said(sent)
    assert f"{_ONLY_1540}申し訳ございません。" in text, text
    assert "上田先生でしたら、60分のお時間もご案内できます。" in text, text
    assert "ほかの日" in text and "ほかのお時間" in text, f"短い枠を選ぶしかないように読ませない: {text}"
    assert text.count("申し訳") == 1, text
    shown = _shown(state)
    assert shown[0] == ("15:40", "時田", 20) and {(n, m) for _s, n, m in shown[1:]} == {("上田", 60)}, shown


@pytest.mark.asyncio
async def test_openings_of_the_same_length_are_told_by_the_length():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_day(sessions, ids)
        sent = await _say_and_accept_the_usual(
            sessions, uid, "明日、60分でお願いします", _new(None, day=DAY, practitioner=None)
        )

    text = _said(sent)
    assert f"{_WED}の時田先生は、もう20分のお時間しか空いておりません。申し訳ございません。" in text, text


@pytest.mark.asyncio
async def test_openings_of_different_lengths_tell_the_longest():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _nobody_has_an_hour(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日、60分でお願いします", _new(None, day=DAY, practitioner=None)
        )

    text = _said(sent)
    assert f"{_WED}は、もう長くても40分のお時間しか空いておりません。申し訳ございません。" in text, text
    assert "先生でしたら、60分" not in text, text


@pytest.mark.asyncio
async def test_a_single_opening_of_the_named_practitioner_is_asked_softly():
    """指名の先生の空きが1つだけ。事情とおわびのあとに「短いお時間でもよろしければ」と聞き、ほかの日も選べると伝える。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _one_gap(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        state = await _state(sessions, uid)
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        rows = await _reservations(sessions, patient_id)

    text = _said(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert f"{_ONLY_1540}申し訳ございません。" in text, text
    assert "短いお時間でもよろしければ" in text and "ほかの日をご希望でしたら" in text, text
    assert text.count("ご予約されますか") == 1 and text.count("申し訳") == 1, text
    assert [b["label"] for b in _buttons(sent)][:2] == ["はい", "いいえ"], _buttons(sent)
    assert _booked(rows, DAY) == ["15:40-16:00"]


@pytest.mark.asyncio
async def test_the_day_can_be_changed_instead_of_the_short_opening():
    """1つだけの案内に「じゃあ明後日は？」。案内した20分ではなく、もとの60分で明後日を探す（D19・R11）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _one_gap(sessions, ids)
        await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "じゃあ明後日は？", {"intent": "question", "date": NEXT_DAY.isoformat()}
        )
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    assert _shown(state) and all(m == 60 for _s, _n, m in _shown(state)), (_said(sent), _shown(state))
    assert "12/24" in _said(sent) and _booked(rows, DAY) == [], _said(sent)


@pytest.mark.asyncio
async def test_today_does_not_invite_another_day():
    """今日の話では、ほかの日を案内しない（D18）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "15:40")
        await _block(sessions, ids["tokita"], TODAY, "16:00", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日、時田先生で60分お願いします", _new(None, day=TODAY))

    text = _said(sent)
    assert "15:40" in text and "20分" in text and "ほかの日" not in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("gaps", [[("15:40", "16:00")], [("14:40", "15:00"), ("15:40", "16:00")]], ids=["one", "two"])
@pytest.mark.parametrize("words, asks", [("やっぱり明日にしてください", "明日は何時"), ("今日は無理です", "何日")])
async def test_the_apology_for_today_is_not_repeated(gaps, words, asks):
    """今日の短い枠を案内しておわびしたあとの「やっぱり明日」「今日は無理です」：おわびは会話の中で1回（CD50）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_tokita(sessions, ids, TODAY, *gaps)
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        first = await _say_and_accept_the_usual(sessions, uid, "今日、時田先生で予約したいです", _new(None, day=TODAY))
        parse = _new(None, day=DAY, practitioner=None) if "明日" in words else {"intent": "other"}
        sent, _ = await _say_at(sessions, uid, _now(10, 18), words, parse)
        rows = await _reservations(sessions, patient_id)

    assert "20分" in _said(first) and _said(first).count("申し訳") == 1, _said(first)
    assert asks in _said(sent) and "申し訳" not in _said(sent), _said(sent)
    assert _booked(rows, TODAY) == [] and _booked(rows, DAY) == []


@pytest.mark.asyncio
async def test_the_asked_hours_are_kept_in_the_circumstances():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, ("09:30", "10:30"), ("14:40", "15:00"))
        await _block(sessions, ids["ueda"], DAY, "09:00", "21:00")
        sent = await _say_and_accept_the_usual(
            sessions, uid, "明日の午後、60分でお願いします",
            {**_new(None, day=DAY, practitioner=None), "constraints": ["window:12:00-24:00"]},
        )

    assert f"{_WED}の午後ですと、時田先生はもう14:40から20分しか空いておりません。" in _said(sent), _said(sent)


@pytest.mark.asyncio
async def test_how_long_is_answered_the_same_way_when_it_is_shorter_than_the_wish():
    """「最大何分なら空いてるの？」（D22）。頼まれた60分に足りないときは、同じ言い方で答える。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _sent = await _offered_on_the_day(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "最大何分なら空いてるの？", {"intent": "question"})

    text = _said(sent)
    assert f"{_ONLY_1540}申し訳ございません。" in text and "短いお時間でもよろしければ" in text, text
    assert "はい、" not in text.split("申し訳")[0], text


@pytest.mark.asyncio
async def test_how_long_is_not_apologised_for_when_the_wish_fits():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, ("11:00", "12:30"))
        await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "最大で何分までできますか？", {"intent": "question"})

    text = _said(sent)
    assert "最大90分までお取りできます" in text and "申し訳" not in text and "しか空いて" not in text, text


# ─── D24：案内のあとの聞き返し ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse, agrees",
    [
        ("もう20分枠以外空いてないってこと？！", {"intent": "question", "duration_minutes": 20, "constraints": ["duration:20"]}, True),
        ("もう20分枠以外空いてないってこと？！", {"intent": "new", "duration_minutes": 20}, True),
        ("それしか空いてないの？", {"intent": "question", "constraints": ["duration_flexible"]}, True),
        ("20分だけですか？", {"intent": "question", "duration_minutes": 20}, True),
        ("ほかは？", {"intent": "question"}, False),
        ("20分だと短いです", {"intent": "new", "duration_minutes": 20}, False),
    ],
)
async def test_asking_what_else_is_answered_and_the_other_practitioner_keeps_the_wished_length(words, parse, agrees):
    """案内した20分を希望と読まない。空きの事情を答え、別の先生は60分のまま案内する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _sent = await _offered_on_the_day(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), words, parse)
        state = await _state(sessions, uid)

    text = _said(sent)
    assert (f"はい、{_ONLY_1540}" if agrees else _ONLY_1540) in text, text
    assert agrees or f"はい、{_WED}" not in text, text
    assert "上田先生でしたら、60分のお時間もご案内できます。" in text, text
    shown = _shown(state)
    assert shown[0] == ("15:40", "時田", 20) and {(n, m) for _s, n, m in shown[1:]} == {("上田", 60)}, shown
    assert state["draft"]["duration_minutes"] == 60, state["draft"]


@pytest.mark.asyncio
async def test_asking_for_other_times_of_the_practitioner_is_answered():
    """「15:40以外の時田先生は？」。時田の空きは15:40だけ、と答える。15:40 を確認に進めない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _sent = await _offered_on_the_day(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "15:40以外の時田先生は？",
            {"intent": "question", "practitioner": "時田", "time": "15:40", "constraints": ["exclude_time:15:40"]},
        )
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    text = _said(sent)
    assert f"{_ONLY_1540}申し訳ございません。" in text, text
    assert _booked(rows, DAY) == [], rows
    assert all(m == 60 for _s, n, m in _shown(state) if n == "上田"), _shown(state)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["それだけですか？", "20分しか取れないんですか？", "ほかの時間はないんですか？"])
async def test_asking_what_else_at_the_yes_no_question_is_not_taken_as_yes(words):
    """指名の先生の1つだけの案内に聞き返した。「はい」とは読まず、事情を答えてもう一度聞く。予約は作らない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _one_gap(sessions, ids)
        await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), words, {"intent": "question"})
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        after = await _reservations(sessions, patient_id)

    text = _said(sent)
    assert f"はい、{_ONLY_1540}申し訳ございません。" in text, text
    assert "上田" not in text, f"指名のときは、その先生だけ（A4）: {text}"
    assert state["mode"] == "autopilot_booking_confirm" and _booked(rows, DAY) == [], state["mode"]
    assert _booked(after, DAY) == ["15:40-16:00"]


@pytest.mark.asyncio
async def test_the_wished_length_comes_back_when_the_day_has_opened_up():
    """聞き返すまでの間に60分の空きができていたら、短い枠の話をせずに60分で案内する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        # 上田は1日ふさがっている。時田は 15:40〜16:00 だけ → あとで 18:00〜19:30 が空く
        await _block(sessions, ids["ueda"], DAY, "09:00", "21:00")
        await _busy_tokita(sessions, ids, DAY, ("15:40", "16:00"), ("18:00", "18:00"), ("19:30", "19:30"))
        await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        await _cancel_block(sessions, ids["tokita"], DAY, "18:00")
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "ほかは？", {"intent": "question"})
        state = await _state(sessions, uid)

    assert "18:00" in _said(sent) and "しか空いて" not in _said(sent), _said(sent)
    assert all(m == 60 for _s, _n, m in _shown(state)), _shown(state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse, minutes",
    [
        ("20分でお願いします", {"intent": "new", "duration_minutes": 20}, 20),
        ("20分だけでもお願いします", {"intent": "new", "duration_minutes": 20}, 20),
    ],
)
async def test_choosing_the_short_length_still_works(words, parse, minutes):
    """20分でよいと言われたら、20分の希望として扱う（D17）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _sent = await _offered_on_the_day(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), words, parse)

    text = _said(sent)
    assert f"{minutes}分" in text and "しか空いて" not in text, text


@pytest.mark.asyncio
async def test_asking_for_other_practitioners_is_answered_with_their_openings():
    """「ほかの先生は空いてますか？」には、上田の60分の空きを答える。上田の枠を20分に縮めない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _sent = await _offered_on_the_day(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "ほかの先生は空いてますか？", {"intent": "question"})
        state = await _state(sessions, uid)

    assert "上田先生でしたら、60分のお時間もご案内できます。" in _said(sent), _said(sent)
    assert {m for _s, n, m in _shown(state) if n == "上田"} == {60}, _shown(state)
