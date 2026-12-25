"""希望の先生のいちばん長く取れる空き枠を案内する（正解 D21・D22）を、本物の PostgreSQL で固定する。

オーナーの判断（2026-12-25）：予約が混んでいる日に、希望の先生で頼まれた施術時間は取れなくても、20分・30分の空きが
あるなら、その開始時刻と施術時間を案内する。「何分なら空いていますか」「いちばん長くできるところ」には、施術時間を
聞き返さずに、その日にいちばん長く取れる空き枠を答える。

見るのは返信の文面・ボタン・会話の状態・予約ボード。AI の読み取りは、2026-12-25 の実機で返ってきた値に固定する
（Gemini は呼ばない）。「いま」は 2026-12-22(火) 10:15 に固定する。
"""
from __future__ import annotations

import re
from datetime import date, timedelta

import pytest

from app.api import line as line_api
from app.services import confirmation, offered_slots, shorten_offer
from app.services.reply_plan import plan_for
from app.services.slot_scorer import build_longest_openings
from tests.test_line_change_buttons_real_db import _get, _reserve
from tests.test_line_change_cancel_real_db import _buttons, clinic
from tests.test_line_change_shorten_real_db import _change, _ready, _span
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import TODAY, _now, _press_at, _say_at, _set_state_at, _start, _state
from tests.test_line_shorten_real_db import _block, _booked, _new, _set_usual_practitioner

DAY = TODAY + timedelta(days=1)
NEXT_DAY = TODAY + timedelta(days=2)
_MINUTES_QUESTION = "何分をご希望"


async def _busy_tokita(sessions, ids, day: date, *gaps: tuple[str, str]) -> None:
    """時田は gaps の間だけ空いている（ほかは予約で埋まっている）。"""
    start = "09:00"
    for gap_start, gap_end in gaps:
        await _block(sessions, ids["tokita"], day, start, gap_start)
        start = gap_end
    await _block(sessions, ids["tokita"], day, start, "21:00")


async def _busy_day(sessions, ids, day: date = DAY) -> None:
    """2026-12-25 の実機の日：時田は 11:45〜12:00・14:40〜15:00・15:40〜16:00 だけ、上田は 09:15〜13:00 が空いている。"""
    await _busy_tokita(sessions, ids, day, ("11:45", "12:00"), ("14:40", "15:00"), ("15:40", "16:00"))
    await _block(sessions, ids["ueda"], day, "09:00", "09:15")
    await _block(sessions, ids["ueda"], day, "13:00", "21:00")


async def _usual_tokita(sessions, ids):
    """いつもの担当が時田の人（担当を名指ししていない）。"""
    uid, patient_id, menus = await _start(sessions, ids)
    await _set_usual_practitioner(sessions, patient_id, menus["muscle"], ids["tokita"])
    return uid, patient_id, menus


def _offered(state: dict) -> list[dict]:
    return (state["draft"].get("autopilot_offer") or {}).get("candidates") or []


def _shown(state: dict) -> list[tuple[str, str, int]]:
    offer = state["draft"].get("autopilot_offer") or {}
    return [
        (c["start"], c["practitioner_name"].replace("見本 ", ""), int(c.get("duration_minutes") or offer["duration_minutes"]))
        for c in _offered(state)
    ]


async def _say_and_accept_the_usual(sessions, uid, words: str, parse: dict):
    """いつもの担当がいる人は、先に「いつもの…でよろしいですか」が出る（正解 C2）。「はい」と答えたあとの返事を返す。"""
    asked, _ = await _say_at(sessions, uid, _now(10, 15), words, parse)
    assert "お探ししてよろしいですか" in _text(asked), _text(asked)
    sent, _ = await _press_at(sessions, uid, _now(10, 15), asked, "はい")
    return sent


# ─── その日のいちばん長い空き枠を探す（コードが空きから決める） ───


@pytest.mark.asyncio
async def test_openings_are_listed_longest_first_then_earliest():
    async with clinic() as (sessions, ids):
        await _start(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, ("09:30", "09:50"), ("11:00", "11:40"), ("14:40", "15:00"), ("17:00", "17:15"))
        async with sessions() as db:
            found = await build_longest_openings(db, DAY, ids["tokita"], max_minutes=60, min_minutes=20)

    shown = [(f"{o.start_min // 60:02d}:{o.start_min % 60:02d}", o.minutes, o.shortened) for o in found]
    assert shown == [("11:00", 40, True), ("09:30", 20, True), ("14:40", 20, True)], "15分の空きは出さない（X6'）"


@pytest.mark.asyncio
async def test_an_opening_longer_than_the_wish_is_cut_to_the_wish():
    async with clinic() as (sessions, ids):
        await _start(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, ("11:00", "13:00"))
        async with sessions() as db:
            found = await build_longest_openings(db, DAY, ids["tokita"], max_minutes=60, min_minutes=20)

    assert [(o.start_min, o.minutes, o.shortened) for o in found] == [(11 * 60, 60, False)]


# ─── D21：希望の先生の短い空き枠を案内する（新しい予約） ───


@pytest.mark.asyncio
async def test_the_usual_practitioners_short_openings_come_before_another_practitioner():
    """「明日お願いします」：時田の60分は無いが、14:40・15:40 なら20分取れる。上田の60分だけを並べない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_day(sessions, ids)
        sent = await _say_and_accept_the_usual(
            sessions, uid, "明日、60分でお願いします", _new(None, day=DAY, practitioner=None)
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _shown(state)[:2] == [("14:40", "時田", 20), ("15:40", "時田", 20)], _shown(state)
    assert _shown(state)[2][1:] == ("上田", 60), "別の先生なら頼まれた施術時間で取れることも、打ち消さずに案内する"
    assert len(_offered(state)) == 3
    assert "14:40" in text and "20分" in text and "60分" in text, text
    assert "11:45" not in text, "20分より短い空きは案内しない（X6'）"
    assert "15:00" not in text and "16:00" not in text, f"終了時刻は言わない（D3）: {text}"
    assert any("20分" in button["label"] for button in _buttons(sent)), _buttons(sent)


@pytest.mark.asyncio
async def test_picking_a_short_opening_and_yes_books_exactly_that_start_and_length():
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_day(sessions, ids)
        sent = await _say_and_accept_the_usual(
            sessions, uid, "明日、60分でお願いします", _new(None, day=DAY, practitioner=None)
        )
        label = next(b["label"] for b in _buttons(sent) if "15:40" in b["label"])
        confirm, _ = await _press_at(sessions, uid, _now(10, 16), sent, label)
        before = _booked(await _reservations(sessions, patient_id), DAY)
        await _press_at(sessions, uid, _now(10, 17), confirm, "はい")
        rows = await _reservations(sessions, patient_id)

    assert before == [], "「はい」の前に予約は作らない（D13）"
    assert "15:40" in _text(confirm), _text(confirm)
    assert _booked(rows, DAY) == ["15:40-16:00"]
    assert [r.practitioner_id for r in rows if _booked([r], DAY)] == [ids["tokita"]]


@pytest.mark.asyncio
async def test_a_named_practitioner_gets_only_that_practitioners_short_openings():
    """名指しなら、その先生の短い空きだけ（別の先生を並べない・A4・CD48）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _busy_day(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _shown(state) == [("14:40", "時田", 20), ("15:40", "時田", 20)], text
    assert "上田" not in text and "先生は、もう20分のお時間しか空いておりません。申し訳ございません。" in text, text


@pytest.mark.asyncio
async def test_a_single_short_opening_is_asked_with_yes_or_no_and_booked():
    """案内が1つなら、案内の文が確認を兼ねる（CD35）。言い方は正解 D23。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, ("15:00", "15:40"))
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        state = await _state(sessions, uid)
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        rows = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "もう15:00から40分しか空いておりません。申し訳ございません。" in text, f"頼まれた施術時間は取れないことも伝える: {text}"
    assert "短いお時間でもよろしければ" in text and "15:00〜の40分" in text, text
    assert _booked(rows, DAY) == ["15:00-15:40"]


@pytest.mark.asyncio
async def test_a_day_and_time_that_is_taken_also_leads_to_the_short_openings():
    """「明日の13時に時田先生で60分」：13時も、その日のほかの時間も60分は取れない → 時田の短い空きを案内する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _busy_day(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の13時に時田先生で60分お願いします", _new("13:00", day=DAY)
        )
        state = await _state(sessions, uid)

    assert _shown(state) == [("14:40", "時田", 20), ("15:40", "時田", 20)], _text(sent)


@pytest.mark.asyncio
async def test_a_taken_time_of_the_usual_practitioner_shows_short_openings_beside_the_other_practitioner():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_day(sessions, ids)
        sent = await _say_and_accept_the_usual(
            sessions, uid, "明日の11時に60分でお願いします", _new("11:00", day=DAY, practitioner=None)
        )
        state = await _state(sessions, uid)

    shown = _shown(state)
    assert ("14:40", "時田", 20) in shown, _text(sent)
    assert ("11:00", "上田", 60) in shown, f"言われた時刻に取れる先生も残す: {shown}"
    assert len(shown) <= 3


@pytest.mark.asyncio
async def test_asking_for_the_whole_day_of_the_practitioner_answers_with_the_short_openings():
    """候補（上田だけ）のあとの「時田先生、一日空いてないの？」（実機 10:45:57）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _busy_day(sessions, ids)
        await _say_at(sessions, uid, _now(10, 15), "明日、上田先生で60分お願いします", _new(None, day=DAY, practitioner="上田"))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "時田先生、一日空いてないの？",
            {"intent": "question", "menu_name": "マッスルセラピー", "constraints": ["ref_practitioner:previous"]},
        )
        state = await _state(sessions, uid)

    assert [c for c in _shown(state) if c[1] == "時田"] == [("14:40", "時田", 20), ("15:40", "時田", 20)], _text(sent)


@pytest.mark.asyncio
async def test_no_short_opening_is_added_when_the_practitioner_has_the_wished_length():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, ("10:00", "10:30"), ("14:00", "15:00"))
        sent = await _say_and_accept_the_usual(
            sessions, uid, "明日、60分でお願いします", _new(None, day=DAY, practitioner=None)
        )
        state = await _state(sessions, uid)

    assert ("14:00", "時田", 60) in _shown(state), _text(sent)
    assert all(minutes == 60 for _start_text, _name, minutes in _shown(state)), _shown(state)


@pytest.mark.asyncio
async def test_a_first_visit_is_not_offered_a_shorter_treatment():
    """初回は60分のまま（A4・CD45）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        for reservation in await _reservations(sessions, patient_id):
            async with sessions() as db:
                await db.delete(await db.get(type(reservation), reservation.id))
                await db.commit()
        await _busy_day(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        state = await _state(sessions, uid)

    assert "20分" not in _text(sent), _text(sent)
    assert all(minutes >= 60 for _start_text, _name, minutes in _shown(state)), _shown(state)


@pytest.mark.asyncio
async def test_an_opening_shorter_than_twenty_minutes_is_not_offered():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, ("11:45", "12:00"))
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "11:45" not in text and "15分" not in text and "空きがございません" in text, text
    assert state["mode"] != "autopilot_booking_confirm"


@pytest.mark.asyncio
async def test_another_day_goes_back_to_the_wished_length():
    """短い空きを案内したあとで別の日を言われたら、頼まれた60分で探す（D19・CD49）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, ("15:00", "15:40"))
        await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "じゃあ明後日にします",
            {"intent": "new", "date": NEXT_DAY.isoformat(), "constraints": []},
        )
        state = await _state(sessions, uid)

    assert _offered(state) and all(m == 60 for _s, _n, m in _shown(state)), (_text(sent), _shown(state))


# ─── D22：「何分なら空いていますか」（新しい予約） ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse",
    [
        ("最大何分だったら空いてますか？", {"intent": "question"}),
        ("何分ならいけるの？", {"intent": "new", "constraints": ["duration_flexible"]}),
        ("１番長くできるところ！", {"intent": "new", "constraints": ["duration:max"]}),
        ("できるだけ長くお願いしたいです", {"intent": "new", "duration_minutes": 120, "constraints": ["duration:120"]}),
        ("時田先生に施術時間短くてもいいからやってほしい", {"intent": "new", "constraints": ["duration_flexible"]}),
    ],
)
async def test_how_long_can_i_have_is_answered_with_the_longest_opening(words, parse):
    """その日の時田のいちばん長い空き（11:00〜の40分）を、開始時刻と施術時間で答えて、よいかを聞く。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, ("09:30", "09:50"), ("11:00", "11:40"))
        await _say_and_accept_the_usual(sessions, uid, "明日、60分でお願いします", _new(None, day=DAY, practitioner=None))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), words, {"menu_name": "マッスルセラピー", **parse})
        state = await _state(sessions, uid)
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        rows = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert _MINUTES_QUESTION not in text, text
    assert "11:00〜" in text and "40分" in text and "時田" in text, text
    assert state["mode"] == "autopilot_booking_confirm", text
    assert _booked(rows, DAY) == ["11:00-11:40"]


async def _nobody_has_an_hour(sessions, ids, day: date = DAY) -> None:
    """だれも60分は取れない日：時田は 15:00〜15:20、上田は 11:00〜11:40 だけ空いている。"""
    await _busy_tokita(sessions, ids, day, ("15:00", "15:20"))
    await _block(sessions, ids["ueda"], day, "09:00", "11:00")
    await _block(sessions, ids["ueda"], day, "11:40", "21:00")


@pytest.mark.asyncio
async def test_without_a_wished_practitioner_the_longest_opening_of_anyone_is_offered():
    """担当の希望が無い人の日に、だれの60分も無い：だれかのいちばん長い空き（上田の40分）を先頭に案内する（D21・D22）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _nobody_has_an_hour(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日、60分でお願いします", _new(None, day=DAY, practitioner=None)
        )
        shown = _shown(await _state(sessions, uid))
        asked, _ = await _say_at(sessions, uid, _now(10, 16), "最大何分だったら空いてますか？", {"intent": "question"})
        state = await _state(sessions, uid)
        back, _ = await _say_at(
            sessions, uid, _now(10, 17), "やっぱり60分でお願いします",
            {"intent": "new", "has_reservation_intent": True, "duration_minutes": 60},
        )

    text = _text(sent)
    assert "12/23(水)は、もう長くても40分のお時間しか空いておりません。申し訳ございません。" in text, text
    assert "先生は、もう" not in text, f"担当を決めていない人に、だれかの空きだけの話をしない: {text}"
    assert shown == [("11:00", "上田", 40), ("15:00", "時田", 20)], text
    assert "11:00〜" in _text(asked) and "40分" in _text(asked) and "上田" in _text(asked), _text(asked)
    assert state["mode"] == "autopilot_booking_confirm", _text(asked)
    assert "11:00" not in _text(back) and "40分" not in _text(back), f"断られた枠を出し直さない: {_text(back)}"


@pytest.mark.asyncio
async def test_as_long_as_possible_answers_the_minutes_question_with_the_menu_limit():
    """施術時間を聞いたあとの「最大で」は、そのメニューのいちばん長い施術時間（黙って60分にしない・実機 11:23:10）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _set_state_at(
            sessions, uid, _now(10, 14), "waiting_time_duration",
            {"date": DAY.isoformat(), "menu_name": "マッスルセラピー", "menu_explicit": True,
             "practitioner_id": ids["tokita"], "practitioner_name": "時田", "practitioner_named": True},
        )
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "最大で",
            {"intent": "new", "duration_minutes": 120, "menu_name": "マッスルセラピー", "constraints": ["duration:120"]},
        )
        state = await _state(sessions, uid)

    assert _MINUTES_QUESTION not in _text(sent), _text(sent)
    assert state["draft"].get("duration_minutes") == 120, (_text(sent), state["draft"])


# ─── D21・D22：予約の変更 ───


async def _asked_minutes(sessions, ids, *, start: str, minutes: int):
    """［施術時間を変更したい］を押して、何分かを聞かれている人（今の予約は時田）。"""
    uid, _patient_id, own, _menus = await _ready(sessions, ids, day=DAY, start=start, minutes=minutes)
    await _set_state_at(
        sessions, uid, _now(10, 14), "autopilot_change_datetime",
        {"autopilot_change_reservation_id": own, "autopilot_change_asked": "duration"},
    )
    return uid, own


_HOW_LONG = [
    ("何分ならいけるの？", {"intent": "question"}),
    ("何分ならいけんの？", {"intent": "new", "constraints": ["duration_flexible"]}),
    ("最大何分までできますか", {"intent": "question"}),
    ("いや、空き時間があるか聞いてるんだけど？", {"intent": "new"}),
    ("空いてる時間で出来るだけ", {"intent": "new", "constraints": ["asap"]}),
    ("できるだけ！", {"intent": "new", "constraints": ["asap"]}),
    ("１番長くできるところ！", {"intent": "new", "constraints": ["duration:max"]}),
    ("短くてもいいです", {"intent": "new", "constraints": ["duration_flexible"]}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("words, parse", _HOW_LONG)
async def test_how_long_while_changing_is_answered_with_the_longest_opening_and_moved_after_yes(words, parse):
    """今の予約は 10:00 から20分。その前後は空いていて、時田は 10:00〜10:50 が取れる（今の予約の枠も空きに数える）。"""
    async with clinic() as (sessions, ids):
        uid, own = await _asked_minutes(sessions, ids, start="10:00", minutes=20)
        await _block(sessions, ids["tokita"], DAY, "09:00", "10:00")
        await _block(sessions, ids["tokita"], DAY, "10:50", "21:00")
        sent, _ = await _say_at(sessions, uid, _now(10, 15), words, parse)
        state = await _state(sessions, uid)
        unmoved = _span(await _get(sessions, own))
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        moved = _span(await _get(sessions, own))

    text = _text(sent)
    assert _MINUTES_QUESTION not in text, f"同じ質問を繰り返さない: {text}"
    assert "10:00〜" in text and "50分" in text, text
    assert state["mode"] == "autopilot_change_confirm", text
    assert unmoved == (f"{DAY:%m-%d} 10:00", "10:20"), "「はい」の前に予約は動かさない"
    assert moved == (f"{DAY:%m-%d} 10:00", "10:50")


@pytest.mark.asyncio
@pytest.mark.parametrize("words, parse", _HOW_LONG[:7])
async def test_how_long_while_changing_says_so_when_nothing_is_longer_than_now(words, parse):
    """実機の場面：今の予約は 15:40 から20分。その日の時田のほかの空きも20分だけ → これより長くは取れないと伝える。"""
    async with clinic() as (sessions, ids):
        uid, own = await _asked_minutes(sessions, ids, start="15:40", minutes=20)
        await _block(sessions, ids["tokita"], DAY, "09:00", "14:40")
        await _block(sessions, ids["tokita"], DAY, "15:00", "15:40")
        await _block(sessions, ids["tokita"], DAY, "16:00", "21:00")
        sent, _ = await _say_at(sessions, uid, _now(10, 15), words, parse)
        unmoved = _span(await _get(sessions, own))

    text = _text(sent)
    assert _MINUTES_QUESTION not in text, text
    assert "20分より長く" in text and "時田" in text and "ほかの日" in text, text
    assert unmoved == (f"{DAY:%m-%d} 15:40", "16:00")


@pytest.mark.asyncio
async def test_a_length_that_does_not_fit_leads_to_the_longest_one_while_changing():
    """「じゃあ60分で」：時田の60分は無いが、11:00〜なら40分取れる。上田だけを並べない（実機 10:50:26）。"""
    async with clinic() as (sessions, ids):
        uid, _own = await _asked_minutes(sessions, ids, start="15:40", minutes=20)
        await _block(sessions, ids["tokita"], DAY, "09:00", "11:00")
        await _block(sessions, ids["tokita"], DAY, "11:40", "15:40")
        await _block(sessions, ids["tokita"], DAY, "16:00", "21:00")
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "じゃあ60分で",
            {"intent": "new", "duration_minutes": 60, "constraints": ["duration:60"]},
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _shown(state)[0] == ("11:00", "時田", 40), (text, _shown(state))
    assert "60分" in text and "40分" in text, text
    assert all(not (s == "15:40" and n == "時田") for s, n, _m in _shown(state)), "今の予約と同じ中身を候補にしない"


@pytest.mark.asyncio
async def test_a_change_to_a_busy_day_offers_the_short_openings_of_the_current_practitioner():
    """「明後日に変えたい」：今の担当（時田）の60分は無い → 時田の20分と、上田の60分を案内する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, day=DAY, start="10:00", minutes=60)
        await _busy_day(sessions, ids, NEXT_DAY)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "明後日に変えたいです", _change(NEXT_DAY))
        state = await _state(sessions, uid)
        label = next(b["label"] for b in _buttons(sent) if "14:40" in b["label"])
        confirm, _ = await _press_at(sessions, uid, _now(10, 16), sent, label)
        await _press_at(sessions, uid, _now(10, 17), confirm, "はい")
        moved = await _get(sessions, own)

    text = _text(sent)
    assert _shown(state)[:2] == [("14:40", "時田", 20), ("15:40", "時田", 20)], (text, _shown(state))
    assert ("上田", 60) in [(n, m) for _s, n, m in _shown(state)], _shown(state)
    assert "60分" in text and "20分" in text, text
    assert _span(moved) == (f"{NEXT_DAY:%m-%d} 14:40", "15:00")
    assert moved.practitioner_id == ids["tokita"]


@pytest.mark.asyncio
async def test_asking_for_the_open_time_of_the_named_practitioner_while_changing():
    """「明後日、時田先生の空いてる時間ある？」（実機 10:59:20）：名指しなので時田の短い空きだけ。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids, day=DAY, start="10:00", minutes=60)
        await _busy_day(sessions, ids, NEXT_DAY)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "12/24 時田先生の空いてる時間ある？",
            {"intent": "question", "date": NEXT_DAY.isoformat(), "constraints": ["ref_practitioner:previous"]},
        )
        state = await _state(sessions, uid)

    assert _shown(state) == [("14:40", "時田", 20), ("15:40", "時田", 20)], (_text(sent), _shown(state))


@pytest.mark.asyncio
async def test_a_change_to_a_taken_time_on_a_busy_day_also_offers_the_short_openings():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids, day=DAY, start="10:00", minutes=60)
        await _busy_day(sessions, ids, NEXT_DAY)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明後日の11時に変えたいです", _change(NEXT_DAY, "11:00")
        )
        state = await _state(sessions, uid)

    assert ("14:40", "時田", 20) in _shown(state), (_text(sent), _shown(state))
    assert ("11:00", "上田", 60) in _shown(state), _shown(state)


@pytest.mark.asyncio
async def test_extending_keeps_the_start_and_tells_how_long_it_can_be():
    """「その施術時間延長できる？」：開始は今のまま、何分まで取れるかを答えて、何分にするかを聞く（実機 10:49:23）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, day=DAY, start="10:00", minutes=20)
        await _block(sessions, ids["tokita"], DAY, "10:50", "21:00")
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "その施術時間延長できる？", {"intent": "new", "constraints": ["duration_flexible"]}
        )
        state = await _state(sessions, uid)
        chosen, _ = await _say_at(
            sessions, uid, _now(10, 16), "40分で", {"intent": "new", "duration_minutes": 40, "constraints": ["duration:40"]}
        )
        await _press_at(sessions, uid, _now(10, 17), chosen, "はい")
        moved = _span(await _get(sessions, own))

    text = _text(sent)
    assert "10:00〜" in text and "50分まで" in text and _MINUTES_QUESTION in text, text
    assert state["mode"] == "autopilot_change_datetime"
    assert moved == (f"{DAY:%m-%d} 10:00", "10:40"), _text(chosen)


@pytest.mark.asyncio
async def test_extending_says_so_when_the_practitioner_has_nothing_longer():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids, day=DAY, start="15:40", minutes=20)
        await _block(sessions, ids["tokita"], DAY, "09:00", "15:40")
        await _block(sessions, ids["tokita"], DAY, "16:00", "21:00")
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "施術時間延長できる？時間はそれでいいから",
            {"intent": "change", "constraints": ["duration_flexible"]},
        )

    text = _text(sent)
    assert "20分より長く" in text and "ご希望日とご希望のお時間" not in text, text


# ─── 「何分なら」と読む言葉・読まない言葉 ───


@pytest.mark.parametrize(
    "words",
    [
        "何分ならいけるの？", "何分ならいけんの？", "何分だったら空いてますか", "何分くらいなら取れますか", "何分まで可能ですか",
        "施術時間最大何分だったら空いてるの", "最大で", "最長でお願いします", "１番長くできるところ！", "一番長いところで",
        "できるだけ長く", "なるべく長めにお願いします", "何分できますか？",
    ],
)
def test_words_that_ask_for_the_longest(words):
    assert shorten_offer.asks_longest(words), words


@pytest.mark.parametrize(
    "words",
    [
        "できるだけ早く", "なるべく早めがいいです", "1番で", "１番でお願いします", "駅から何分ですか", "施術は何分かかりますか",
        "何分前に行けばいいですか", "何分まで遅れても大丈夫ですか", "60分でお願いします", "何時まで空いてますか", "一番早いところで",
        "最大何人まで予約できますか",
    ],
)
def test_words_that_do_not_ask_for_the_longest(words):
    assert not shorten_offer.asks_longest(words), words


# ─── だれの空きを尋ねているか ───


@pytest.mark.parametrize(
    "words, who",
    [
        ("時田先生、一日空いてないの？", "見本 時田"),
        ("12/24 時田先生の空いてる時間ある？", "見本 時田"),
        ("上田先生は何時なら空いてますか", "見本 上田"),
        ("上田さん埋まってる？", "見本 上田"),
        ("院長先生の空きはありますか", "院長"),
        ("時田先生しか空いてないの？", None),
        ("時田先生以外で空いてる先生はいますか", None),
        ("時田先生が空いてなければ上田先生で", None),
        ("時田先生か上田先生の空いてる時間ある？", None),
        ("時田先生に聞きたいことがあります", None),
        ("空いてる時間ありますか", None),
    ],
)
def test_whose_openings_are_asked(words, who):
    assert confirmation.asked_openings_of(words, ["見本 時田", "見本 上田"]) == who, words


@pytest.mark.asyncio
async def test_another_day_after_picking_a_short_opening_goes_back_to_the_wished_length():
    """20分の枠を選んだあとで別の日を言われたときも、頼まれた60分で探す（D19・CD49）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _busy_day(sessions, ids)
        offered, _ = await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        label = next(b["label"] for b in _buttons(offered) if "14:40" in b["label"])
        await _press_at(sessions, uid, _now(10, 16), offered, label)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 17), "やっぱり明後日でお願いします",
            {"intent": "new", "date": NEXT_DAY.isoformat(), "constraints": []},
        )
        state = await _state(sessions, uid)

    assert "20分" not in _text(sent), _text(sent)
    assert int(state["draft"].get("duration_minutes") or 0) == 60, (_text(sent), state["draft"].get("duration_minutes"))


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["change", "new"])
async def test_not_in_time_then_tomorrow_searches_tomorrow_without_the_time_the_clinic_picked(intent):
    """「今日このあと」→ 11:00 の確認 →「間に合わないよ」→「やっぱ明日にして」：明日の空きを案内する。

    2026-12-25 の実機：「明日」を受け取らずに日時を聞き直し、次の「明日」では、患者さんが言っていない 11:00 を引きずった
    （正解 D8・D19）。
    """
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_day(sessions, ids)
        usual, _ = await _say_at(sessions, uid, _now(10, 43), "予約お願いします", {"intent": "new"})
        await _press_at(sessions, uid, _now(10, 43), usual, "はい")
        asked, _ = await _say_at(
            sessions, uid, _now(10, 44), "今日このあと", _new(None, constraints=["after:10:44", "duration:60"])
        )
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _text(asked)
        await _say_at(sessions, uid, _now(10, 45), "間に合わないよ", {"intent": "other"})
        sent, _ = await _say_at(
            sessions, uid, _now(10, 46), "やっぱ明日にして",
            {"intent": intent, "date": DAY.isoformat(), "practitioner": "時田", "constraints": ["duration:60"]},
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _shown(state)[:2] == [("14:40", "時田", 20), ("15:40", "時田", 20)], (text, _shown(state))
    assert "11:00" not in text, f"患者さんが言っていない時刻を引きずらない: {text}"


# ─── 今日の枠が1つも無いとき：お急ぎなら電話か窓口へ（B11） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("asked_at, tells_the_phone", [((10, 15), True), ((22, 30), False)])
async def test_nothing_left_today_tells_whom_to_ask_in_a_hurry_while_the_clinic_is_open(asked_at, tells_the_phone):
    """新しい予約：今日の枠が1つも無いときは、電話番号と窓口も案内する。医院が閉まったあとは、つながらないので言わない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        for who in ("tokita", "ueda"):
            await _block(sessions, ids[who], TODAY, "09:00", "21:00")
        sent, _ = await _say_at(sessions, uid, _now(*asked_at), "今日の15時から60分でお願いします", _new("15:00"))

    text = _text(sent)
    assert "何日" in text, text
    assert ("03-6426-6974" in text and "窓口" in text) is tells_the_phone, text


@pytest.mark.asyncio
async def test_nothing_left_today_for_a_change_tells_whom_to_ask_in_a_hurry():
    """予約の変更でも同じ。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids)
        for who in ("tokita", "ueda"):
            await _block(sessions, ids[who], TODAY, "09:00", "21:00")
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の15時に変更したいです", _change(TODAY, "15:00"))
        kept = await _get(sessions, own)

    text = _text(sent)
    assert "何日" in text and "03-6426-6974" in text and "窓口" in text, text
    assert kept.start_time.astimezone(_now(10, 15).tzinfo).date() != TODAY


# ─── 「40分でしたら」と案内されたあとの「30分でもだめですか？」 ───


@pytest.mark.parametrize("text, is_reason", [
    ("30分でもだめですか？", False), ("20分でも無理ですか", False), ("15時でも難しいでしょうか？", False), ("30分でもダメ？", False),
    ("今日はだめなんです", True), ("15時は無理です", True), ("明日も無理なので", True), ("その日はだめですか、仕事なので", True),
])
def test_asking_whether_even_that_is_impossible_is_not_a_reason_to_refuse(text, is_reason):
    """「30分でもだめですか」は、30分を頼む言い方。断る理由（その中の数字は頼んだものではない）に数えない。"""
    assert offered_slots.gives_a_reason(text) is is_reason


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["30分でもだめですか？", "30分でも無理ですか"])
async def test_a_shorter_wish_after_the_longest_opening_is_shown_is_followed(words):
    """新しい予約：空きが1つ（40分）だけの日に、40分の確認のあとで30分を頼まれたら、30分で確認し直す。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], DAY, "09:00", "15:00")
        await _block(sessions, ids["tokita"], DAY, "15:40", "21:00")
        await _block(sessions, ids["ueda"], DAY, "09:00", "21:00")
        offered, _ = await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        assert "40分" in _text(offered) and "15:00" in _text(offered), _text(offered)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), words, {"intent": "new", "has_reservation_intent": True, "duration_minutes": 30}
        )
        state = await _state(sessions, uid)

    assert "15:00" in _text(sent) and "15:30" in _text(sent), _text(sent)
    assert int(state["draft"].get("duration_minutes") or 0) == 30, _text(sent)


# ─── 短い枠を案内したあとの「やっぱり60分で」：断られた枠を出し直さない ───


@pytest.mark.asyncio
@pytest.mark.parametrize("gaps", [[("14:40", "15:00"), ("15:40", "16:00")], [("14:40", "15:10")]])
@pytest.mark.parametrize("words", ["やっぱり60分でお願いします", "いや、60分がいいです"])
async def test_going_back_to_the_full_length_does_not_repeat_the_short_openings(gaps, words):
    """短い枠を案内したあとで、もとの60分を言い直された。同じ短い枠をもう一度すすめず、日にちをうかがう（CD24・CD46）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        begin = "09:00"
        for start, end in [*gaps, ("21:00", "21:00")]:
            await _block(sessions, ids["tokita"], DAY, begin, start)
            begin = end
        await _block(sessions, ids["ueda"], DAY, "09:00", "21:00")
        offered, _ = await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        assert "14:40" in _text(offered), _text(offered)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), words, {"intent": "new", "has_reservation_intent": True, "duration_minutes": 60}
        )

    text = _text(sent)
    assert "14:40" not in text and "20分" not in text and "30分" not in text, text
    # 短い枠は空いているので「空きがございません」と言い切らない。今日でなければ、別の日を案内してもよい
    assert "60分の空きがございません" in text or "別の日をご案内します" in text, text


@pytest.mark.asyncio
async def test_the_short_openings_are_shown_again_when_only_the_day_is_repeated():
    """もとの分数を言い直したのでなければ（「明日の時田先生でお願い」）、短い枠をもう一度案内する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], DAY, "09:00", "14:40")
        await _block(sessions, ids["tokita"], DAY, "15:10", "21:00")
        await _block(sessions, ids["ueda"], DAY, "09:00", "21:00")
        await _say_at(sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _new(None, day=DAY))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "明日の時田先生でお願いします", _new(None, day=DAY))

    assert "14:40" in _text(sent) and ("30分" in _text(sent) or "15:10" in _text(sent)), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("gaps", [[("14:40", "15:00"), ("15:40", "16:00")], [("14:40", "15:10")]])
async def test_in_a_change_going_back_to_the_full_length_does_not_repeat_the_short_openings(gaps):
    """変更でも同じ：短い枠を案内したあとの「やっぱり60分で」に、同じ短い枠を出し直さない。予約はそのまま。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids)
        begin = "09:00"
        for start, end in [*gaps, ("21:00", "21:00")]:
            await _block(sessions, ids["tokita"], NEXT_DAY, begin, start)
            begin = end
        await _block(sessions, ids["ueda"], NEXT_DAY, "09:00", "21:00")
        before = await _get(sessions, own)
        offered, _ = await _say_at(sessions, uid, _now(10, 15), "明後日の15時に変更できますか？", _change(NEXT_DAY, "15:00"))
        assert "14:40" in _text(offered), _text(offered)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "やっぱり60分でお願いします", {"intent": "change", "duration_minutes": 60}
        )
        after = await _get(sessions, own)

    text = _text(sent)
    assert "14:40" not in text and "20分" not in text and "30分" not in text, text
    assert re.search(r"60分[^。]*ございません", text) or "別の日" in text, text
    assert _span(before) == _span(after)


@pytest.mark.asyncio
async def test_in_a_change_going_back_after_the_longest_answer_names_the_wanted_length():
    """「最大で何分ですか」に20分と答えたあとの「やっぱり60分で」。無いのは60分の空きで、20分の空きが無いとは言わない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids)
        await _block(sessions, ids["tokita"], NEXT_DAY, "09:00", "14:40")
        await _block(sessions, ids["tokita"], NEXT_DAY, "15:00", "21:00")
        await _block(sessions, ids["ueda"], NEXT_DAY, "09:00", "21:00")
        before = await _get(sessions, own)
        await _say_at(sessions, uid, _now(10, 14), "予約を変更したいです", {"intent": "change"})
        offered, _ = await _say_at(
            sessions, uid, _now(10, 15), "明後日なら最大で何分いけますか？", _change(NEXT_DAY)
        )
        assert "20分" in _text(offered) and "14:40" in _text(offered), _text(offered)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "やっぱり60分でお願いします", {"intent": "change", "duration_minutes": 60}
        )
        after = await _get(sessions, own)

    text = _text(sent)
    assert "20分" not in text and "14:40" not in text, text
    assert re.search(r"60分[^。]*ございません", text) or "別の日" in text, text
    assert _span(before) == _span(after)


# ─── 「最大◯分」「◯分の空きがございません」は、探した範囲のとおりに言う ───


@pytest.mark.asyncio
async def test_a_short_wish_does_not_call_the_wanted_length_the_longest():
    """終日空いている日の「短い時間でもいい」。言われていた60分で取れるだけで、「最大60分まで」ではない（もっと長くも取れる）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _say_and_accept_the_usual(sessions, uid, "明日の空きを教えてください", _new(None, day=DAY, practitioner=None))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "短い時間でもいいのでできませんか？",
            {"intent": "new", "constraints": ["duration_flexible"]},
        )

    text = _text(sent)
    assert "60分" in text and "時田" in text, text
    assert "最大" not in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, time_text, gaps, start, minutes, scope",
    [
        ("11時からだと最大何分ですか？", "11:00", [("09:30", "10:30"), ("11:00", "11:40")], "11:00", 40, "11:00〜でしたら、"),
        ("14時からだと最大何分ですか？", "14:00", [("09:30", "10:30"), ("15:00", "15:30")], "15:00", 30, "14:00以降でしたら、"),
    ],
)
async def test_how_long_from_a_time_says_from_when(words, time_text, gaps, start, minutes, scope):
    """朝に60分の空きがある日の「11時からだと最大何分」。その日の最大が40分、とは言わない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, *gaps)
        await _say_and_accept_the_usual(sessions, uid, "明日、60分でお願いします", _new(None, day=DAY, practitioner=None))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), words, {"intent": "question", "time": time_text})

    text = _text(sent)
    assert f"{start}〜" in text and f"最大{minutes}分" in text, text
    assert re.search(rf"{re.escape(scope)}最大{minutes}分", text), text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, constraint, scope",
    [
        ("明日の午後、60分でお願いします", "window:12:00-24:00", "午後"),
        ("明日の13時以降で、60分お願いします", "after:13:00", "13:00以降"),
        ("明日の13時から17時の間で、60分お願いします", "window:13:00-17:00", "13:00〜17:00"),
    ],
)
async def test_no_opening_in_the_asked_hours_is_not_said_of_the_whole_day(words, constraint, scope):
    """午前に60分の空きがある日の「午後に60分」。無いのは午後の60分で、その日の60分ではない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_tokita(sessions, ids, DAY, ("09:30", "10:30"), ("14:40", "15:00"))
        await _block(sessions, ids["ueda"], DAY, "09:00", "21:00")
        sent = await _say_and_accept_the_usual(
            sessions, uid, words, {**_new(None, day=DAY, practitioner=None), "constraints": [constraint]}
        )

    text = _text(sent)
    assert "14:40〜" in text and "20分" in text, text
    assert re.search(rf"{re.escape(scope)}ですと、[^。]*もう14:40から20分しか空いておりません", text), text


@pytest.mark.asyncio
async def test_no_opening_in_the_asked_hours_is_not_said_of_the_whole_day_while_changing():
    """変更でも同じ：「明後日の午後に変えたい」。午前には60分の空きがある。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids, day=DAY, start="10:00", minutes=60)
        await _busy_tokita(sessions, ids, NEXT_DAY, ("09:30", "10:30"), ("14:40", "15:00"))
        await _block(sessions, ids["ueda"], NEXT_DAY, "09:00", "21:00")
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明後日の午後に変えたいです", _change(NEXT_DAY, constraints=["window:12:00-24:00"])
        )

    text = _text(sent)
    assert "14:40〜" in text and "20分" in text, text
    assert re.search(r"午後ですと、[^。]*もう14:40から20分しか空いておりません", text), text


@pytest.mark.asyncio
async def test_looking_only_later_than_the_booking_is_not_said_of_the_whole_day():
    """「もっと遅い時間に」。探したのは今の予約より後ろだけ。朝の60分の空きまで無いとは言わない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids, day=DAY, start="11:00", minutes=60)
        await _block(sessions, ids["tokita"], DAY, "12:00", "14:40")
        await _block(sessions, ids["tokita"], DAY, "15:00", "21:00")
        await _block(sessions, ids["ueda"], DAY, "09:00", "21:00")
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の予約、もっと遅い時間に変えたいです", {"intent": "change", "constraints": ["later"]}
        )

    text = _text(sent)
    assert "12/23(水)は、" not in text, text
    assert re.search(r"12/23\(水\)で今のご予約より遅いお時間ですと、[^。]*20分のお時間しか空いておりません", text), text


@pytest.mark.parametrize(
    "window, outside_current, said",
    [
        ((None, None), False, ""),
        ((0, 24 * 60), False, ""),
        ((0, 12 * 60), False, "午前中"),
        ((12 * 60, 24 * 60), False, "午後"),
        ((18 * 60, 24 * 60), False, "18:00以降"),
        ((None, 15 * 60 + 30), False, "15:30まで"),
        ((13 * 60, 17 * 60), False, "13:00〜17:00"),
        ((None, 659), True, "今のご予約より早いお時間"),
        ((605, None), True, "今のご予約より遅いお時間"),
        # 「もっと早く」の範囲（10:59まで）を覚えたまま別の日を言われたとき。言っていない時刻は書かない
        ((None, 659), False, "ご希望のお時間帯"),
    ],
)
def test_the_searched_hours_are_named_as_the_patient_said_them(window, outside_current, said):
    assert line_api._searched_hours(window, outside_current=outside_current) == said


@pytest.mark.parametrize("count", [1, 2])
def test_wording_that_drops_the_searched_hours_is_rejected(count):
    """AI が言い回しを整えて「午後は」を落としたら、整える前の文を送る。"""
    rows = [
        {"date": DAY.isoformat(), "start": start, "duration_minutes": 20, "practitioner_name": "見本 時田", "label": f"12/23(水) {start}〜（担当: 見本 時田）"}
        for start in ("14:40", "15:40")[:count]
    ]
    note = "12/23(水)の午後ですと、見本 時田先生はもう20分のお時間しか空いておりません。申し訳ございません。"
    if count == 1:
        plan = line_api._fit_confirm_plan_for(rows[0], 20, unavailable_note=note)
        plan.keep.append("午後")
    else:
        plan = plan_for("offer_alternatives", {"alternatives": rows, "show_minutes": True, "fit_note": note, "fit_scope": "午後"})
    whole = plan.render()
    assert plan.rejects(whole) is None
    assert plan.rejects(whole.replace("12/23(水)の午後ですと", "12/23(水)ですと"))
