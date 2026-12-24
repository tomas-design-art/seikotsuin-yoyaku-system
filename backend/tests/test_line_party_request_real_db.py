"""LINE自動予約：人数・同伴と、別の人の予約（旅 J72・正解 Q10・CD05・IN12・IN43・場面ごとの A50・A85）を、本物の PostgreSQL で固定する。

決めごと：
  - 人数・同伴は、日時などだけ受けて今の手続きを進める。確認と確定の文に、この予約は1名分であることと、複数名分は電話で承ることを入れる。
    候補の選択・確認の出し直しのあとも消えない。はい として予約を作らない。何人分もの予約は作らない
  - 確定の直後の「あと妻の分もお願いします」は CD05（1名分・電話）。予約も下書きも始めない。変更の直後は、その予約の変更の話として日時を聞く
  - 取消の一覧・取消の確認・変更の一覧では、伝えて同じものを出し直す。取り消さない
  - 別の人の予約は、作らない・消さない・変えない。電話を案内し、いまの質問・確認・候補・一覧をそのまま出し直す
  - 本人確認の途中でも同じ。日時などは覚え、登録のあとの確認と確定の文に入れる

「いま」は 2026-12-22(火)。AI の読み取りは固定（Gemini は呼ばない）。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.models.menu import Menu
from app.models.patient import Patient
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import _buttons, _patient, clinic
from tests.test_line_change_cancel_real_db import _state as _state_now
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_identity_wish_real_db import _set_context
from tests.test_line_menu_real_db import _reservations
from tests.test_line_over_limit_minutes_real_db import (
    _NEW_MODES,
    _future,
    _heard,
    _one_reservation,
    _reach,
    _usual,
)
from tests.test_line_same_day_lead_real_db import (
    TODAY,
    _new,
    _now,
    _press_at,
    _say_at,
    _set_state_at,
    _start,
    _state,
)
from tests.test_line_setup_wishes_real_db import (
    _DRAFTS,
    _MODES,
    _NOTHING,
    NAME_PHONE,
    UID,
    _asks,
    _asks_date_and_time,
    _enter,
    _register_as_new,
    _wish,
)
from tests.test_line_setup_wishes_real_db import _reservations as _all_reservations
from tests.test_line_setup_wishes_real_db import _tomorrow as _tomorrow_by_the_wall_clock

TOMORROW = TODAY + timedelta(days=1)
AT = _now(10, 15)
ONE_PERSON = "1名分"
BY_PHONE = "お電話で承ります"
NOT_BY_LINE = "ご本人以外の方"
CALL_US = "医院に直接お電話ください"

#: 正誤表の A50 の例文
PARTY_TEXTS = ["2人分お願いします", "家族と一緒に行きたいです", "子ども連れで行きたいです", "友達と2人で行きたいんですが"]
#: 正誤表の A85 の例文
OTHER_TEXTS = [
    "母の予約をお願いしたいです",
    "夫の代わりにキャンセルしたいです",
    "妻の予約を変更したいんですが",
    "息子の予約を取りたいです",
]
#: 日時の無い文の読み取り（人数は AI の項目に無いので、予約したい気持ちだけが返る）
_WISH_ONLY = {"intent": "new", "has_reservation_intent": True, "date": None, "time": None, "menu_name": None, "practitioner": None}
_OTHER_PARSE = {
    "母の予約をお願いしたいです": _WISH_ONLY,
    "夫の代わりにキャンセルしたいです": {"intent": "cancel"},
    "妻の予約を変更したいんですが": {"intent": "change"},
    "息子の予約を取りたいです": _WISH_ONLY,
}


def _party(**extra) -> dict:
    return {**_WISH_ONLY, **extra}


def _tomorrow(hhmm: str | None, **extra) -> dict:
    return _new(hhmm, date=TOMORROW.isoformat(), **extra)


def _start_of(row) -> str:
    return row.start_time.astimezone(JST).strftime("%m-%d %H:%M")


def _tells_one_person(sent) -> bool:
    return ONE_PERSON in _text(sent) and BY_PHONE in _text(sent)


def _labels(sent) -> list[str]:
    return [button.get("label") for button in _buttons(sent)]


def _without_note(state: dict) -> dict:
    """下書きのうち、患者さんから聞いた中身（1名分と伝える印は除く）。"""
    return {k: v for k, v in _heard(state).items() if k != "one_person_note"}


# ─── 旅 J72：初めての人が「2人で」と言う → 確認 → 確定 → 「あと妻の分も」 ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text", ["明日の15時に2人で予約したいです", "明日の15時に家族と一緒に行きたいです", "明日15時、子どもも連れて行っていいですか？予約したいです"]
)
async def test_j72_the_confirmation_and_the_booked_message_say_it_is_for_one_person(text):
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        parse = _party(date=TOMORROW.isoformat(), time="15:00")
        confirm, _ = await _say_at(sessions, uid, AT, text, parse)
        before = _future(await _reservations(sessions, patient_id))
        booked, _ = await _press_at(sessions, uid, AT, confirm, "はい")
        rows = _future(await _reservations(sessions, patient_id))
        wife, _ = await _say_at(sessions, uid, AT, "あと妻の分もお願いします", _party())
        state = await _state(sessions, uid)
        after = _future(await _reservations(sessions, patient_id))

    assert "15:00" in _text(confirm) and _tells_one_person(confirm) and _labels(confirm) == ["はい", "いいえ"], _text(confirm)
    assert before == [], "はい の前に予約を作った"
    assert _tells_one_person(booked), _text(booked)
    assert [_start_of(r) for r in rows] == ["12-23 15:00"] and rows[0].practitioner_id == ids["tokita"]
    # CD05：いま確定した予約は1名分・複数名分は電話。日時は聞かず、新しい予約も始めない
    assert ONE_PERSON in _text(wife) and CALL_US in _text(wife), _text(wife)
    assert "日時" not in _text(wife) and "お時間" not in _text(wife), _text(wife)
    assert state["mode"] in (None, "idle") and not state["draft"], state
    assert [r.id for r in after] == [r.id for r in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", PARTY_TEXTS)
@pytest.mark.parametrize("parse", [_party(), {"intent": "other", "has_reservation_intent": False}, {"intent": "other", "needs_human": True}])
async def test_with_nothing_in_progress_the_date_is_asked_with_the_note(text, parse):
    """日時が無ければ日時を聞く。AI がどう読んでも、電話の案内だけで止めない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        asked, _ = await _say_at(sessions, uid, AT, text, parse)
        state = await _state(sessions, uid)
        confirm, _ = await _say_at(sessions, uid, AT, "明日の15時でお願いします", _tomorrow("15:00"))
        booked, _ = await _press_at(sessions, uid, AT, confirm, "はい")
        rows = _future(await _reservations(sessions, patient_id))

    assert _tells_one_person(asked) and "日" in _text(asked) and "時" in _text(asked), _text(asked)
    assert _text(asked).count(ONE_PERSON) == 1, _text(asked)
    assert state["mode"] == "waiting_datetime", state["mode"]
    assert "15:00" in _text(confirm) and _tells_one_person(confirm), _text(confirm)
    assert _tells_one_person(booked), _text(booked)
    assert [_start_of(r) for r in rows] == ["12-23 15:00"]


@pytest.mark.asyncio
async def test_a_first_visitor_who_only_says_two_people_is_told_through_to_the_end():
    """初回の人は、日時を聞いているあいだ場面が動かない。それでも確認と確定の文から消えない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        asked, _ = await _say_at(sessions, uid, AT, "2人で行きたいです", _party())
        confirm, _ = await _say_at(sessions, uid, AT, "明日の15時で", _party(date=TOMORROW.isoformat(), time="15:00"))
        booked, _ = await _press_at(sessions, uid, AT, confirm, "はい")
        rows = await _reservations(sessions, patient_id)

    assert _tells_one_person(asked) and "日" in _text(asked), _text(asked)
    assert _tells_one_person(confirm) and _tells_one_person(booked), _text(confirm) + _text(booked)
    assert [_start_of(r) for r in rows] == ["12-23 15:00"]


@pytest.mark.asyncio
async def test_a_person_with_a_reservation_gets_a_new_booking_not_a_double_of_the_old_one():
    """予約がある人の人数の文：今ある予約を2人分に変えたことにしない（A50 の P01・P06〜P10）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus, own = await _one_reservation(sessions, ids)
        before = await _get(sessions, own)
        sent, _ = await _say_at(sessions, uid, AT, "明後日の11時に2人で予約したいです", _party(date=(TODAY + timedelta(days=2)).isoformat(), time="11:00"))
        for _ in range(3):
            if "はい" not in _labels(sent):
                break
            last = sent
            sent, _ = await _press_at(sessions, uid, AT, sent, "はい")
        kept = await _get(sessions, own)
        rows = _future(await _reservations(sessions, patient_id))

    assert _tells_one_person(last) and _tells_one_person(sent), _text(last) + _text(sent)
    assert (kept.start_time, kept.end_time, kept.status) == (before.start_time, before.end_time, before.status)
    assert sorted(_start_of(r) for r in rows) == ["12-23 15:00", "12-24 11:00"]


# ─── 新しい予約の途中：今の質問・確認・候補を続け、確認と確定の文に残る ───


@pytest.mark.asyncio
@pytest.mark.parametrize("where", sorted(_NEW_MODES))
@pytest.mark.parametrize("text", PARTY_TEXTS)
async def test_midway_the_same_question_is_shown_again_with_the_note(where, text):
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        before_sent = await _reach(where, sessions, ids, uid, patient_id, menus)
        before = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, AT, text, _party())
        after = await _state(sessions, uid)
        again, _ = await _say_at(sessions, uid, AT, text, _party())
        rows = _future(await _reservations(sessions, patient_id))

    assert before["mode"] == _NEW_MODES[where]
    for message in (sent, again):
        assert _tells_one_person(message) and before_sent[-1]["text"] in _text(message), _text(message)
        assert _text(message).count(ONE_PERSON) == 1, "同じことを2度書いた: " + _text(message)
        assert _labels(message) == _labels(before_sent)
    assert after["mode"] == before["mode"] and _without_note(after) == _without_note(before)
    assert rows == [], "はい として予約を作った"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["booking_confirm", "slot_confirm", "usual"])
@pytest.mark.parametrize("by_button", [True, False])
async def test_yes_after_the_note_books_one_and_says_so(where, by_button):
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _reach(where, sessions, ids, uid, patient_id, menus)
        sent, _ = await _say_at(sessions, uid, AT, "2人分お願いします", _party())
        texts = [_text(sent)]
        for _ in range(3):
            if "はい" not in _labels(sent):
                break
            if by_button:
                sent, _ = await _press_at(sessions, uid, AT, sent, "はい")
            else:
                sent, _ = await _say_at(sessions, uid, AT, "はい", {"intent": "other", "confirm": "yes"})
            texts.append(_text(sent))
        rows = _future(await _reservations(sessions, patient_id))
        state = await _state(sessions, uid)

    assert len(rows) == 1, texts
    assert all(ONE_PERSON in text and BY_PHONE in text for text in texts), texts
    assert not state["draft"], "予約を取ったあとも下書きに残っている: " + str(state["draft"])


@pytest.mark.asyncio
async def test_the_note_stays_through_the_candidates_and_the_repeated_confirmation():
    """候補を選んだあとの確認・分からない返事のあとの出し直し・確定まで消えない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        offered, _ = await _say_at(sessions, uid, AT, "明日、2人で予約したいです", {**_tomorrow(None)})
        label = next(label for label in _labels(offered) if ":" in (label or ""))
        picked, _ = await _press_at(sessions, uid, AT, offered, label)
        unclear, _ = await _say_at(sessions, uid, AT, "うーん", {"intent": "other"})
        booked, _ = await _press_at(sessions, uid, AT, unclear, "はい")
        rows = _future(await _reservations(sessions, patient_id))

    for sent in (offered, picked, unclear, booked):
        assert _tells_one_person(sent), _text(sent)
        assert _text(sent).count(ONE_PERSON) == 1, _text(sent)
    assert [_start_of(r) for r in rows] == [f"12-23 {label.split()[1]}"]


@pytest.mark.asyncio
async def test_the_note_stays_when_the_time_is_said_again():
    """確認の途中で、人数を言わずに時刻だけ言い直しても、1名分の一文は消えない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _say_at(sessions, uid, AT, "明日の15時に2人で予約したいです", _tomorrow("15:00"))
        restated, _ = await _say_at(sessions, uid, AT, "やっぱり16時でお願いします", _tomorrow("16:00"))
        booked, _ = await _press_at(sessions, uid, AT, restated, "はい")
        rows = _future(await _reservations(sessions, patient_id))

    assert "16:00" in _text(restated)
    for sent in (restated, booked):
        assert _tells_one_person(sent) and _text(sent).count(ONE_PERSON) == 1, _text(sent)
    assert [_start_of(r) for r in rows] == ["12-23 16:00"]


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["booking_confirm", "slot_confirm"])
async def test_a_new_time_with_two_people_changes_only_the_time(where):
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _reach(where, sessions, ids, uid, patient_id, menus)
        sent, _ = await _say_at(sessions, uid, AT, "やっぱり16時に2人でお願いします", _party(time="16:00"))
        rows = _future(await _reservations(sessions, patient_id))

    assert _tells_one_person(sent) and "はい" in _labels(sent), _text(sent)
    # 選んだ候補の確認の途中で時刻を言い直したときの確かめ直し（A07 の P20）は、人数と関係のない別の直し。ここでは予約を作らないことだけを見る
    assert where == "slot_confirm" or "16:00" in _text(sent), _text(sent)
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["はい、2人でお願いします", "15時で2人分お願いします"])
async def test_yes_together_with_two_people_shows_the_confirmation_once_more(text):
    """1名分だとまだ伝えていない確認への「はい、2人で」では予約を作らず、1名分と入れた同じ確認を出す（A50 の P19・P20）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _reach("booking_confirm", sessions, ids, uid, patient_id, menus)
        sent, _ = await _say_at(sessions, uid, AT, text, _party(time="15:00", confirm="yes"))
        rows = _future(await _reservations(sessions, patient_id))
        booked, _ = await _press_at(sessions, uid, AT, sent, "はい")
        after = _future(await _reservations(sessions, patient_id))

    assert rows == [], "1名分だと伝える前に予約を作った"
    assert "15:00" in _text(sent) and _tells_one_person(sent) and "はい" in _labels(sent), _text(sent)
    assert len(after) == 1 and _tells_one_person(booked)


@pytest.mark.asyncio
async def test_the_first_of_the_month_question_is_shown_again():
    """「◯月1日のことですか？」の確認（P21）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _reach("ask_datetime", sessions, ids, uid, patient_id, _menus)
        asked, _ = await _say_at(sessions, uid, AT, "1日空いてない？", {"intent": "question"})
        before = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, AT, "2人分お願いします", _party())
        after = await _state(sessions, uid)
        await _press_at(sessions, uid, AT, sent, "はい")  # 1月1日は休診日
        picked, _ = await _say_at(sessions, uid, AT, "1月5日の15時でお願いします", _new("15:00", date="2027-01-05"))

    assert before["mode"] == after["mode"] == "autopilot_date_confirm"
    assert asked[-1]["text"] in _text(sent) and _tells_one_person(sent), _text(sent)
    assert "15:00" in _text(picked) and _tells_one_person(picked), _text(picked)


@pytest.mark.asyncio
async def test_the_previous_minutes_question_is_shown_again():
    """前回と同じ分数でよいかの確認（P12）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _set_state_at(
            sessions, uid, AT, "autopilot_confirm_previous",
            {"date": TOMORROW.isoformat(), "time": "15:00", "menu_id": menus["muscle"], "menu_name": "マッスルセラピー", "autopilot_previous_minutes": 40},
        )
        question = {"type": "text", "text": "前回と同じ施術時間（40分）でよろしいですか？"}
        await _set_context(sessions, uid, "last_prompt", [question])
        sent, _ = await _say_at(sessions, uid, AT, "2人分お願いします", _party())
        after = await _state(sessions, uid)

    assert after["mode"] == "autopilot_confirm_previous"
    assert question["text"] in _text(sent) and _tells_one_person(sent), _text(sent)


@pytest.mark.asyncio
async def test_stopping_and_starting_again_does_not_carry_the_note_over():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        await _say_at(sessions, uid, AT, "明日の15時に2人で予約したいです", _tomorrow("15:00"))
        await _say_at(sessions, uid, AT, "やっぱりやめます", {"intent": "other"})
        sent, _ = await _say_at(sessions, uid, AT, "明日の16時に予約したいです", _tomorrow("16:00"))

    assert "16:00" in _text(sent) and ONE_PERSON not in _text(sent), _text(sent)


# ─── 確定の直後・変更の直後 ───


async def _booked(sessions, ids):
    uid, patient_id, menus = await _start(sessions, ids)
    sent = await _reach("booking_confirm", sessions, ids, uid, patient_id, menus)
    await _press_at(sessions, uid, AT, sent, "はい")
    return uid, patient_id


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["あと妻の分もお願いします", *PARTY_TEXTS])
@pytest.mark.parametrize("parse", [_party(), {"intent": "other", "reply_action": "no_reply", "has_reservation_intent": False}])
async def test_right_after_booking_it_only_tells_one_person(text, parse):
    async with clinic() as (sessions, ids):
        uid, patient_id = await _booked(sessions, ids)
        before = _future(await _reservations(sessions, patient_id))
        sent, _ = await _say_at(sessions, uid, AT, text, parse)
        state = await _state(sessions, uid)
        after = _future(await _reservations(sessions, patient_id))

    assert ONE_PERSON in _text(sent) and CALL_US in _text(sent), _text(sent)
    assert "日時" not in _text(sent) and not _buttons(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state
    assert [(r.id, r.start_time, r.end_time) for r in after] == [(r.id, r.start_time, r.end_time) for r in before]


@pytest.mark.asyncio
async def test_later_the_same_day_it_does_not_say_just_now():
    """確定したことは同じ日のうちは覚えている（Q43）。数時間後の返事に「ただいま」と書かない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _booked(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(18, 0), "あと妻の分もお願いします", _party())

    assert ONE_PERSON in _text(sent) and CALL_US in _text(sent) and "ただいま" not in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_right_after_booking_a_date_starts_a_new_booking():
    """確定の直後の日時だけの文は、新しい予約か変更かを聞き、選ばれたほうで進める（P02 の A06・A08。Q19 で2択に変わったため書き直し）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _booked(sessions, ids)
        day = (TODAY + timedelta(days=2)).isoformat()
        asked, _ = await _say_at(sessions, uid, AT, "明後日の11時も2人でお願いします", _new("11:00", date=day))
        sent, _ = await _press_at(sessions, uid, AT, asked, "新しく予約する")
        booked, _ = await _press_at(sessions, uid, AT, sent, "はい")
        rows = _future(await _reservations(sessions, patient_id))

    assert _labels(asked) == ["新しく予約する", "予約を変更する"] and "11:00" in _text(asked), _text(asked)
    assert "11:00" in _text(sent) and _tells_one_person(sent), _text(sent)
    assert _tells_one_person(booked)
    assert sorted(_start_of(r) for r in rows) == ["12-23 15:00", "12-24 11:00"]


async def _changed(sessions, ids):
    uid, patient_id, _menus, own = await _one_reservation(sessions, ids)
    await _say_at(sessions, uid, AT, "予約を変更したいです", {"intent": "change", "date": None, "time": None})
    sent, _ = await _say_at(sessions, uid, AT, "16時でお願いします", _party(time="16:00"))
    await _press_at(sessions, uid, AT, sent, "はい")
    assert (await _get(sessions, own)).start_time.astimezone(JST).strftime("%H:%M") == "16:00"
    return uid, patient_id, own


@pytest.mark.asyncio
async def test_right_after_a_change_it_is_about_that_reservation():
    """変更の直後の人数の文は、その予約の変更の話。日時を聞き、確認と変更完了の文に1名分（A50 の P03）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, own = await _changed(sessions, ids)
        asked, _ = await _say_at(sessions, uid, AT, "2人分お願いします", _party())
        state = await _state(sessions, uid)
        confirm, _ = await _say_at(sessions, uid, AT, "17時でお願いします", _party(time="17:00"))
        done, _ = await _press_at(sessions, uid, AT, confirm, "はい")
        moved = await _get(sessions, own)
        rows = _future(await _reservations(sessions, patient_id))

    assert _tells_one_person(asked) and "時" in _text(asked), _text(asked)
    assert state["mode"] == "autopilot_change_datetime" and state["draft"]["autopilot_change_reservation_id"] == own
    assert "17:00" in _text(confirm) and _tells_one_person(confirm), _text(confirm)
    assert _tells_one_person(done), _text(done)
    assert _start_of(moved) == "12-23 17:00" and len(rows) == 1


@pytest.mark.asyncio
async def test_right_after_a_change_a_time_with_two_people_moves_that_reservation():
    async with clinic() as (sessions, ids):
        uid, patient_id, own = await _changed(sessions, ids)
        confirm, _ = await _say_at(sessions, uid, AT, "17時に2人でお願いします", _party(time="17:00"))
        await _press_at(sessions, uid, AT, confirm, "はい")
        moved = await _get(sessions, own)
        rows = _future(await _reservations(sessions, patient_id))

    assert "17:00" in _text(confirm) and _tells_one_person(confirm), _text(confirm)
    assert _start_of(moved) == "12-23 17:00" and len(rows) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["booked", "own"])
@pytest.mark.parametrize(
    "text", ["2人で行くので16時にしてもらえますか", "妻も一緒に行くので、16時に変更できますか", "家族で伺うので16時にずらしてください"]
)
async def test_moving_the_reservation_because_of_company_is_still_a_change(where, text):
    """人数のほかに「16時に変更」「ずらして」と頼まれたら、今ある予約の変更。新しい予約の聞き取りに変えて、二重に取らない。

    「16時にして」だけなら、新しい予約とも変更とも書いていないので2択で聞く（A61。Q19 の決めで書き直し）。
    """
    async with clinic() as (sessions, ids):
        if where == "booked":
            uid, patient_id = await _booked(sessions, ids)
        else:
            uid, patient_id, _menus, _own = await _one_reservation(sessions, ids)
        confirm, _ = await _say_at(sessions, uid, AT, text, {"intent": "change", "date": None, "time": "16:00"})
        if "にして" in text:
            assert _labels(confirm) == ["新しく予約する", "予約を変更する"] and "16:00" in _text(confirm), _text(confirm)
            confirm, _ = await _press_at(sessions, uid, AT, confirm, "予約を変更する")
        state = await _state(sessions, uid)
        before = [_start_of(r) for r in _future(await _reservations(sessions, patient_id))]
        done, _ = await _press_at(sessions, uid, AT, confirm, "はい")
        rows = [_start_of(r) for r in _future(await _reservations(sessions, patient_id))]

    assert state["mode"] == "autopilot_change_confirm", (state["mode"], _text(confirm))
    assert "16:00" in _text(confirm) and _tells_one_person(confirm), _text(confirm)
    assert before == ["12-23 15:00"] and rows == ["12-23 16:00"], (before, rows)
    assert _tells_one_person(done), _text(done)


# ─── 取消・変更の途中 ───


async def _reach_existing(where: str, sessions, ids, uid, patient_id, menus):
    """取消・変更の場面まで進める。返すのは最後に送られた返事。"""
    if where in {"cancel_select", "change_select"}:
        await _reserve(sessions, patient_id, ids["tokita"], TOMORROW + timedelta(days=1), "11:00", 60, menus["muscle"], menus["self_pay_color"])
    if where.startswith("cancel"):
        return (await _say_at(sessions, uid, AT, "キャンセルしたいです", {"intent": "cancel"}))[0]
    if where == "consultation":
        return (await _say_at(sessions, uid, AT, "施術のことで相談したいのですが", {"intent": "other", "needs_human": True, "has_reservation_intent": False}))[0]
    if where == "late":
        return (await _say_at(sessions, uid, AT, "10分ほど遅れそうです", {"intent": "change", "date": None, "time": None}))[0]
    sent, _ = await _say_at(sessions, uid, AT, "予約を変更したいです", {"intent": "change", "date": None, "time": None})
    button = {"datetime": "日時を変更したい", "duration": "施術時間を変更したい", "menu": "メニューの内容を変更したい", "practitioner": "施術者を変更したい"}
    if where in button:
        sent, _ = await _press_at(sessions, uid, AT, sent, button[where])
    elif where == "confirm":
        sent, _ = await _say_at(sessions, uid, AT, "16時でお願いします", _party(time="16:00"))
    return sent


_EXISTING_MODES = {
    "cancel_select": "autopilot_cancel_select",
    "cancel_confirm": "autopilot_cancel_confirm",
    "change_select": "autopilot_change_select",
    "what": "autopilot_change_datetime",
    "datetime": "autopilot_change_datetime",
    "duration": "autopilot_change_datetime",
    "menu": "autopilot_change_datetime",
    "practitioner": "autopilot_change_datetime",
    "confirm": "autopilot_change_confirm",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("where", sorted(_EXISTING_MODES))
@pytest.mark.parametrize("text", PARTY_TEXTS[:2])
async def test_with_an_existing_reservation_the_same_question_is_shown_again(where, text):
    async with clinic() as (sessions, ids):
        uid, patient_id, menus, own = await _one_reservation(sessions, ids)
        before_sent = await _reach_existing(where, sessions, ids, uid, patient_id, menus)
        before = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, AT, text, _party())
        after = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert before["mode"] == after["mode"] == _EXISTING_MODES[where], (before["mode"], after["mode"])
    assert _tells_one_person(sent) and before_sent[-1]["text"] in _text(sent), _text(sent)
    assert _labels(sent) == _labels(before_sent)
    assert _without_note(after) == _without_note(before)
    if where in {"cancel_select", "cancel_confirm", "change_select"}:
        assert "one_person_note" not in after["draft"], "取消・一覧の場面では人数を覚えない"
    assert kept.status == "CONFIRMED" and _start_of(kept) == "12-23 15:00"


@pytest.mark.asyncio
async def test_the_change_confirmation_and_the_done_message_say_one_person():
    async with clinic() as (sessions, ids):
        uid, patient_id, menus, own = await _one_reservation(sessions, ids)
        await _reach_existing("what", sessions, ids, uid, patient_id, menus)
        confirm, _ = await _say_at(sessions, uid, AT, "明日の16時に2人でお願いします", _party(date=TOMORROW.isoformat(), time="16:00"))
        done, _ = await _press_at(sessions, uid, AT, confirm, "はい")
        moved = await _get(sessions, own)

    assert "16:00" in _text(confirm) and _tells_one_person(confirm) and "はい" in _labels(confirm), _text(confirm)
    assert _tells_one_person(done), _text(done)
    assert _start_of(moved) == "12-23 16:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["late", "consultation"])
async def test_after_a_late_notice_or_a_consultation_the_date_is_asked(where):
    """遅刻・相談の案内のあと（P32・P33）：日時を聞く。日時があれば変更の確認へ。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus, own = await _one_reservation(sessions, ids)
        await _reach_existing(where, sessions, ids, uid, patient_id, menus)
        before = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, AT, "2人分お願いします", _party())
        after = await _state(sessions, uid)
        confirm, _ = await _say_at(sessions, uid, AT, "16時にしてください", _party(time="16:00"))
        kept = await _get(sessions, own)

    assert before["draft"].get("autopilot_change_opened_by"), before
    assert after["mode"] == "autopilot_change_datetime" and after["draft"]["autopilot_change_reservation_id"] == own
    assert _tells_one_person(sent) and "ご希望日" in _text(sent), _text(sent)
    assert "16:00" in _text(confirm) and _tells_one_person(confirm), _text(confirm)
    assert _start_of(kept) == "12-23 15:00"


@pytest.mark.asyncio
async def test_cancelling_with_two_people_cancels_as_usual():
    """「2人で予約していたのをキャンセルしたい」は、いつもの取消の確認へ。はい の前に取り消さない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus, own = await _one_reservation(sessions, ids)
        sent, _ = await _say_at(sessions, uid, AT, "明日、2人で行けなくなったのでキャンセルしたいです", {"intent": "cancel"})
        state = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert state["mode"] == "autopilot_cancel_confirm" and "キャンセル" in _text(sent), _text(sent)
    assert kept.status == "CONFIRMED"


# ─── 別の人の予約：作らない・消さない・変えない ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text", OTHER_TEXTS)
@pytest.mark.parametrize("with_own", [True, False])
async def test_another_persons_booking_is_only_guided_to_the_phone(text, with_own):
    async with clinic() as (sessions, ids):
        if with_own:
            uid, patient_id, _menus, _own = await _one_reservation(sessions, ids)
        else:
            uid, patient_id, _menus = await _start(sessions, ids)
        before = await _reservations(sessions, patient_id)
        sent, _ = await _say_at(sessions, uid, AT, text, _OTHER_PARSE[text])
        state = await _state(sessions, uid)
        after = await _reservations(sessions, patient_id)

    assert NOT_BY_LINE in _text(sent) and CALL_US in _text(sent) and not _buttons(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state
    assert [(r.id, r.status, r.start_time) for r in after] == [(r.id, r.status, r.start_time) for r in before]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "主人が明日行けなくなったのでキャンセルしたいです",
        "夫が急に行けなくなりました。キャンセルできますか",
        "私の予約はそのままで、母の予約をキャンセルしたいです",
        "予約はそのままで、妻の分だけキャンセルしてください",
    ],
)
async def test_the_own_cancel_confirmation_is_not_shown_for_someone_else(text):
    """来られないのが別の人なら、ご本人の予約の取り消しの確認は出さない（A85 の「やってはいけないこと」）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus, own = await _one_reservation(sessions, ids)
        sent, _ = await _say_at(sessions, uid, AT, text, {"intent": "cancel"})
        state = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert NOT_BY_LINE in _text(sent) and CALL_US in _text(sent) and not _buttons(sent), _text(sent)
    assert state["mode"] in (None, "idle") and kept.status == "CONFIRMED", state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "母の予約はそのままで、私の予約をキャンセルしたいです",
        "母の予約と重なったのでキャンセルしたいです",
        "子どもが熱を出して行けなくなったのでキャンセルしたいです",
        "前回は2人でしたが、今回は1人です。キャンセルしたいです",
    ],
)
async def test_the_own_cancel_is_not_refused_because_someone_is_mentioned(text):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus, own = await _one_reservation(sessions, ids)
        sent, _ = await _say_at(sessions, uid, AT, text, {"intent": "cancel"})
        state = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert state["mode"] == "autopilot_cancel_confirm" and NOT_BY_LINE not in _text(sent), _text(sent)
    assert ONE_PERSON not in _text(sent) and kept.status == "CONFIRMED", _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", sorted(_NEW_MODES))
@pytest.mark.parametrize("text", OTHER_TEXTS)
async def test_midway_another_persons_booking_keeps_the_own_booking(where, text):
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        before_sent = await _reach(where, sessions, ids, uid, patient_id, menus)
        before = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, AT, text, _OTHER_PARSE[text])
        after = await _state(sessions, uid)
        rows = _future(await _reservations(sessions, patient_id))

    assert NOT_BY_LINE in _text(sent) and CALL_US in _text(sent), _text(sent)
    assert before_sent[-1]["text"] in _text(sent) and _labels(sent) == _labels(before_sent), _text(sent)
    assert after["mode"] == before["mode"] and after["draft"] == before["draft"]
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("where", [*sorted(_EXISTING_MODES), "late", "consultation"])
@pytest.mark.parametrize("text", OTHER_TEXTS[:2])
async def test_another_persons_booking_does_not_touch_the_own_reservation(where, text):
    async with clinic() as (sessions, ids):
        uid, patient_id, menus, own = await _one_reservation(sessions, ids)
        before_sent = await _reach_existing(where, sessions, ids, uid, patient_id, menus)
        before = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, AT, text, _OTHER_PARSE[text])
        after = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert NOT_BY_LINE in _text(sent) and CALL_US in _text(sent), _text(sent)
    assert _labels(sent) == _labels(before_sent)
    assert after["mode"] == before["mode"] and after["draft"] == before["draft"]
    assert kept.status == "CONFIRMED" and _start_of(kept) == "12-23 15:00"


@pytest.mark.asyncio
async def test_mother_and_me_is_the_own_booking_with_company():
    """「母と私の予約」は本人の予約＋同伴（Claude Code が決めたこと）。電話だけに回さない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, AT, "明日の15時に母と私の予約をお願いしたいです", _tomorrow("15:00"))

    assert "15:00" in _text(sent) and _tells_one_person(sent) and NOT_BY_LINE not in _text(sent), _text(sent)


# ─── まぎらわしい文は、人数の話にしない ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "明日の15時に1人60分でお願いします",
        "明日の15時に大人1名でお願いします",
        "明日の15時でお願いします。二人目の子が生まれて腰がつらいです",
        "明日の15時、2人の先生のうちどちらでもいいです",
        "明日の15時でお願いします。子どもが熱を出したら連絡します",
        "妻の予約と同じ日の、明日の15時にお願いします",
        "弟の予約の後の15時でお願いします",
        "妻が通っている時田先生に明日の15時で予約したいです",
        "明日の15時でお願いします。前回は2人で行きましたが今回は1人です",
    ],
)
async def test_other_sentences_do_not_get_the_note(text):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, AT, text, _tomorrow("15:00"))
        state = await _state(sessions, uid)

    assert "15:00" in _text(sent) and ONE_PERSON not in _text(sent) and NOT_BY_LINE not in _text(sent), _text(sent)
    assert "one_person_note" not in state["draft"]


# ─── メニューの一番長い分数など、ほかの案内と重なっても落とさない ───


@pytest.mark.asyncio
async def test_two_people_and_too_many_minutes_tells_both():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, AT, "明日の15時から2人で3時間お願いします", _tomorrow("15:00", duration_minutes=180))

    assert "120分まで" in _text(sent) and _tells_one_person(sent), _text(sent)


@pytest.mark.asyncio
async def test_the_usual_and_two_people_shows_the_usual_with_the_note():
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _usual(sessions, patient_id, menus, practitioner_id=ids["tokita"])
        async with sessions() as db:
            assert (await db.get(Patient, patient_id)).default_menu_id == menus["muscle"]
            assert (await db.get(Menu, menus["muscle"])).name
        sent, _ = await _say_at(sessions, uid, AT, "明日の15時に、いつもので2人でお願いします", _party(date=TOMORROW.isoformat(), time="15:00"))
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_booking_confirm" and _tells_one_person(sent), _text(sent)
    assert "マッスルセラピー" in _text(sent) and "時田" in _text(sent) and "15:00" in _text(sent), _text(sent)


# ─── 本人確認の途中（P36〜P38） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("text", PARTY_TEXTS)
async def test_during_the_identity_entry_the_note_is_told_and_the_question_goes_on(mode, text):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, mode)
        sent, _ = await say(sessions, UID, text, _party())
        state = await _state_now(sessions, UID)

    assert state["mode"] == mode and _asks(sent, mode) and _tells_one_person(sent), _text(sent)
    assert {k: v for k, v in state["draft"].items() if k.startswith("setup_")} == _DRAFTS[mode], "入力できた分が変わった"
    assert not state["context_data"].get("identity_unclear"), "人数の話を、分からない返事に数えた"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("text", OTHER_TEXTS)
async def test_during_the_identity_entry_another_persons_booking_is_guided_to_the_phone(mode, text):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, mode)
        sent, _ = await say(sessions, UID, text, _OTHER_PARSE[text])
        state = await _state_now(sessions, UID)

    assert state["mode"] == mode and _asks(sent, mode), _text(sent)
    assert NOT_BY_LINE in _text(sent) and CALL_US in _text(sent), _text(sent)
    assert _wish(state) is None, "別の人の予約を、この人の希望として覚えた"
    assert {k: v for k, v in state["draft"].items() if k.startswith("setup_")} == _DRAFTS[mode]
    assert not state["context_data"].get("identity_unclear")


@pytest.mark.asyncio
async def test_two_people_said_before_registering_is_in_the_confirmation_and_the_booked_message():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        first, _ = await say(sessions, UID, "明日の10時に2人で予約したいです", _tomorrow_by_the_wall_clock())
        confirm = await _register_as_new(sessions, _tomorrow_by_the_wall_clock())
        booked, _ = await press(sessions, UID, confirm, "はい", {})
        rows = await _all_reservations(sessions)

    assert _asks(first, NAME_PHONE) and _tells_one_person(first), _text(first)
    assert "10:00" in _text(confirm) and _tells_one_person(confirm), _text(confirm)
    assert _tells_one_person(booked), _text(booked)
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_only_two_people_said_before_registering_is_still_told_after_the_date():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        await say(sessions, UID, "2人分お願いします", _party())
        asked = await _register_as_new(sessions, _party())
        confirm, _ = await say(sessions, UID, "明日の10時でお願いします", _tomorrow_by_the_wall_clock())

    assert "LINE連携が完了しました" in _text(asked) and _asks_date_and_time(asked) and _tells_one_person(asked), _text(asked)
    assert "10:00" in _text(confirm) and _tells_one_person(confirm), _text(confirm)


@pytest.mark.asyncio
async def test_the_date_said_after_two_people_keeps_both():
    """人数を先に、日時を次の通で言う。どちらも覚える。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        await say(sessions, UID, "2人分お願いします", _party())
        await say(sessions, UID, "明日の10時に予約したいです", _tomorrow_by_the_wall_clock())
        confirm = await _register_as_new(sessions, _tomorrow_by_the_wall_clock())

    assert "10:00" in _text(confirm) and _tells_one_person(confirm), _text(confirm)


# ─── ほかの用件と一緒に言われたとき ───


@pytest.mark.asyncio
async def test_the_own_wish_goes_on_when_another_persons_booking_is_asked_together():
    """本人の希望と別の人の予約が、別の文で1通に入っている。別の人の分は電話を案内し、本人の分だけ進める（A85・原則6）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        text = "明日の15時に予約したいです。母の予約もお願いします"
        sent, _ = await _say_at(sessions, uid, AT, text, _tomorrow("15:00"))
        booked, _ = await _press_at(sessions, uid, AT, sent, "はい")
        rows = _future(await _reservations(sessions, patient_id))

    assert NOT_BY_LINE in _text(sent) and "15:00" in _text(sent) and "はい" in _labels(sent), _text(sent)
    assert len(rows) == 1 and NOT_BY_LINE not in _text(booked), _text(booked)


#: 別の人の予約の話を、2つの文に分けて言った1通（日時だけの文が、ご本人の希望に見える）
_OTHER_IN_TWO_SENTENCES = [
    ("母の予約をお願いしたいです。明日の15時でお願いします", _tomorrow("15:00")),
    ("明日の15時に予約したいです。母の予約です", _tomorrow("15:00")),
    ("夫の予約をキャンセルしたいです。明日の15時のです", {"intent": "cancel"}),
    ("明日の15時の予約をキャンセルしたいです。夫の分です", {"intent": "cancel"}),
    ("予約をキャンセルしたいです。夫の分です", {"intent": "cancel"}),
    ("妻の予約を変更したいです。明日の16時にお願いします", _tomorrow("16:00", intent="change")),
    ("母の予約をキャンセルしたいです。私も腰が痛いです", {"intent": "cancel"}),
    ("母の件です。明日の15時の予約をキャンセルしたいです", {"intent": "cancel"}),
    ("明日の15時に予約しているのですが、母の予約もお願いします", _tomorrow("15:00")),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["own", "idle", "booking_confirm", "ask_datetime"])
@pytest.mark.parametrize("text, parse", _OTHER_IN_TWO_SENTENCES)
async def test_another_persons_booking_told_in_two_sentences_is_not_the_own_request(where, text, parse):
    """日時や「キャンセルしたい」が別の文に分かれていても、ご本人の予約・取り消し・変更の確認は出さない（A85）。"""
    async with clinic() as (sessions, ids):
        if where == "own":
            uid, patient_id, _menus, _own = await _one_reservation(sessions, ids)
            asked = []
        else:
            uid, patient_id, menus = await _start(sessions, ids)
            asked = [] if where == "idle" else await _reach(where, sessions, ids, uid, patient_id, menus)
        before_state = await _state(sessions, uid)
        before = await _reservations(sessions, patient_id)
        sent, _ = await _say_at(sessions, uid, AT, text, parse)
        state = await _state(sessions, uid)
        after = await _reservations(sessions, patient_id)

    assert NOT_BY_LINE in _text(sent) and CALL_US in _text(sent), _text(sent)
    assert _labels(sent) == (_labels(asked) if asked else []), _text(sent)
    assert state["draft"] == before_state["draft"], state["draft"]
    assert (state["mode"] or "idle") == (before_state["mode"] or "idle"), state["mode"]
    assert [(r.id, r.status, r.start_time) for r in after] == [(r.id, r.status, r.start_time) for r in before]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, parse, mode, part",
    [
        ("予約をキャンセルしたいです。母の予約もキャンセルしてください", {"intent": "cancel"}, "autopilot_cancel_confirm", "15:00"),
        ("妻の予約もキャンセルしたいです。私の予約をキャンセルしてください", {"intent": "cancel"}, "autopilot_cancel_confirm", "15:00"),
        ("予約を変更したいです。妻の予約も変更したいです", {"intent": "change"}, "autopilot_change_datetime", "変更"),
        ("予約したいです。母の予約もお願いします", _WISH_ONLY, "waiting_datetime", "日"),
        ("料金はいくらですか？子どもの予約もしたいです", {"intent": "question", "has_reservation_intent": False}, None, "料金"),
        ("予約をキャンセルしたいのですが、母の予約もキャンセルできますか", {"intent": "cancel"}, "autopilot_cancel_confirm", "15:00"),
        (
            "明日の16時に変更したいんですけど、母の予約も変更できますか",
            _tomorrow("16:00", intent="change"),
            "autopilot_change_confirm",
            "16:00",
        ),
    ],
)
async def test_the_own_request_without_a_date_also_goes_on(text, parse, mode, part):
    """ご本人の取り消し・変更・質問も、別の人の予約の話と一緒に言われたからといって捨てない（原則6）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus, own = await _one_reservation(sessions, ids)
        sent, _ = await _say_at(sessions, uid, AT, text, parse)
        state = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert _text(sent).count(NOT_BY_LINE) == 1 and part in _text(sent), _text(sent)
    assert (state["mode"] or "idle") == (mode or "idle"), state["mode"]
    assert kept.status == "CONFIRMED"


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["駐車場はありますか？", "予約の時間を教えてください。", "今日の予約に遅れます。"])
async def test_a_question_beside_another_persons_booking_gets_the_same_answer(question):
    """質問や遅れる連絡も捨てない。電話の案内のあとに、それだけを送ったときと同じ返事が続く（原則6）。"""
    parse = {"intent": "question", "has_reservation_intent": False}
    replies = []
    for text in (question, question + "母の予約もお願いします"):
        async with clinic() as (sessions, ids):
            uid, _patient_id, _menus, _own = await _one_reservation(sessions, ids)
            sent, _ = await _say_at(sessions, uid, AT, text, parse)
            replies.append((_text(sent), (await _state(sessions, uid))["mode"]))

    (alone, alone_mode), (both, both_mode) = replies
    assert NOT_BY_LINE in both and both.endswith(alone), both
    assert both_mode == alone_mode


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [text for text, _parse in _OTHER_IN_TWO_SENTENCES[:4]])
async def test_during_the_entry_another_persons_date_is_not_remembered(text):
    """本人確認の途中でも同じ。別の人の予約の日時を、ご本人の希望として覚えない（A85 の P36〜P38）。"""
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        sent, _ = await say(sessions, UID, text, _WISH_ONLY)
        state = await _state_now(sessions, UID)

    assert NOT_BY_LINE in _text(sent) and "ご希望を承りました" not in _text(sent), _text(sent)
    assert _wish(state) is None and not state["draft"].get("setup_name"), state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text", ["はい。母の予約もお願いします", "はい、妻の予約もお願いします", "はい、お願いします。母の予約もお願いします"]
)
async def test_yes_together_with_another_persons_booking_does_not_book_yet(text):
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        asked = await _reach("booking_confirm", sessions, ids, uid, patient_id, menus)
        sent, _ = await _say_at(sessions, uid, AT, text, {**_WISH_ONLY, "confirm": "yes"})
        rows = _future(await _reservations(sessions, patient_id))
        booked, _ = await _press_at(sessions, uid, AT, sent, "はい")
        after = _future(await _reservations(sessions, patient_id))

    assert rows == [], "別の人の話の1通で予約を作った"
    assert NOT_BY_LINE in _text(sent) and asked[-1]["text"] in _text(sent), _text(sent)
    assert len(after) == 1, _text(booked)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["booking_confirm", "slot_confirm", "candidates"])
async def test_two_people_said_again_and_again_is_not_an_unclear_answer(where):
    """人数を何度言われても、分からない返事に数えない（やり直し・電話の案内にしない・A50）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        asked = await _reach(where, sessions, ids, uid, patient_id, menus)
        sent = []
        for text in ["2人分お願いします", "2人でお願いします", "家族と一緒に行きたいです", "友達と2人で行きたいんですが"]:
            sent, _ = await _say_at(sessions, uid, AT, text, _party())
            assert _tells_one_person(sent) and _text(sent).count(ONE_PERSON) == 1, _text(sent)
            assert _labels(sent) == _labels(asked), _text(sent)
        rows = _future(await _reservations(sessions, patient_id))

    assert rows == []


@pytest.mark.asyncio
async def test_a_question_together_with_two_people_is_answered_and_the_confirmation_stays():
    """「2人でお願いします。駐車場はありますか」：人数と質問の両方に答え、確認を出し直す（原則2・Q27）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        asked = await _reach("booking_confirm", sessions, ids, uid, patient_id, menus)
        text = "2人でお願いします。駐車場はありますか？"
        sent, _ = await _say_at(sessions, uid, AT, text, {"intent": "question", "has_reservation_intent": False})
        state = await _state(sessions, uid)
        rows = _future(await _reservations(sessions, patient_id))

    assert rows == [] and state["mode"] == "autopilot_booking_confirm"
    assert _tells_one_person(sent) and _labels(sent) == _labels(asked), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["母の予約もお願いします", "母の予約をお願いしたいです"])
async def test_the_name_with_another_persons_booking_is_still_taken_as_the_name(other):
    """氏名・電話番号と一緒に別の人の予約を言われた。氏名は本人のものとして受け、別の人の分は電話を案内する。"""
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        text = "見本 次郎 090-0000-0456\n" + other
        sent, _ = await say(sessions, UID, text, _WISH_ONLY)
        state = await _state_now(sessions, UID)

    assert NOT_BY_LINE in _text(sent), _text(sent)
    # 氏名の形は今までの読み方のまま（空白を詰める）
    assert state["draft"].get("setup_name") == "見本次郎" and _wish(state) is None, state["draft"]


@pytest.mark.asyncio
async def test_two_people_in_english_is_the_same():
    """外国語でも同じ扱い（Q25）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, AT, "Can I book for two people tomorrow at 3pm?", _tomorrow("15:00"))
        rows = _future(await _reservations(sessions, patient_id))

    assert "15:00" in _text(sent) and _tells_one_person(sent) and rows == [], _text(sent)
