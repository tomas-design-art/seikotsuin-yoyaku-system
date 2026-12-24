"""LINE自動予約：確認（はい／いいえ）の途中で、確認と違う日時・担当・分数・メニュー・時間帯を言われたとき。本物の PostgreSQL で固定する。

「確認と同じ内容の言い直し」の点検で見つかった穴（2026-12-23）：
  - 選んだ枠の確認中の「15時でお願いします」「12/29で」「保険延長にしてください」「午前で」に、前の枠の確認を出し直し、
    2回目で「最初からやり直してください」になった。「保険診療でお願いします」は、前のメニューのまま予約が確定した。
  - 最終確認中の「自費診療で」「保険で」も、前のメニューのまま予約が確定した。「夕方がいいです」には前の時刻の確認を出し直した。
  - 変更の確認中の「17時で」「12/29で」「30分で」に、前の変更先の確認を出し直した。

決めごと：
  - D13・D8・原則1：新しい希望は捨てずに受け、予約表は新しい内容の「はい」まで変えない。
  - D4・D10・D14：言われた時刻が空いていればその枠の確認、空いていなければそのことを伝えて近い枠。
  - 正誤表 P19・P20・P34 の A06・A07・A11・A20・A22・A25・A35・A47・A59。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.utils.datetime_jst import JST
from tests.test_line_change_cancel_real_db import _buttons, _day, _patient, _reservation, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_menu_real_db import _reservations
from tests.test_line_r5_confirm_real_db import _label, _ready, _reserve

_UNCLEAR = "autopilot_confirm_unclear"
_START_OVER = "最初からやり直してください"


def _md(day) -> str:
    return f"{day.month}/{day.day}"


async def _pick_14(sessions, uid, day) -> None:
    """「午後で」→ 候補 → ボタン。14:00〜15:00 時田 マッスルセラピー60分の、選んだ枠の確認まで進める。"""
    sent, _ = await say(
        sessions, uid, f"{_md(day)}の午後にマッスルセラピー60分でお願いします",
        {"intent": "new", "date": day.isoformat(), "time": "14:00", "duration_minutes": 60, "menu_name": "マッスルセラピー"},
    )
    label = next(b["label"] for b in _buttons(sent) if "14:00" in b["label"])
    sent, _ = await press(sessions, uid, sent, label)
    state = await _state(sessions, uid)
    assert state["mode"] == "autopilot_slot_confirm" and "14:00" in _text(sent) and "時田" in _text(sent), _text(sent)


async def _confirm_14(sessions, uid, day, menu="マッスルセラピー", minutes=60) -> None:
    """14:00 時田 の最終確認まで進める。"""
    sent, _ = await say(
        sessions, uid, f"{_md(day)}の14時に{menu}{minutes}分でお願いします",
        {"intent": "new", "date": day.isoformat(), "time": "14:00", "duration_minutes": minutes, "menu_name": menu},
    )
    assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _text(sent)


async def _change_to_16(sessions, ids, uid, patient_id, menus, day) -> int:
    """14:00〜15:00 時田の予約を、16:00 へ変える確認まで進める。"""
    rid = await _reserve(sessions, patient_id, ids["tokita"], day, "14:00", 60, menus["muscle"], menus["self_pay_color"])
    await say(sessions, uid, "予約を変更したい", {"intent": "change"})
    sent, _ = await say(
        sessions, uid, f"{_md(day)}の16時でお願いします", {"intent": "change", "date": day.isoformat(), "time": "16:00"}
    )
    assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm" and "16:00" in _text(sent), _text(sent)
    return rid


def _is_confirmation(sent) -> bool:
    return [b.get("label") for b in _buttons(sent)] == ["はい", "いいえ"]


# ─── 選んだ枠の確認中（P19） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text,parsed,shift,begin,finish,name", [
    ("15時でお願いします", {"time": "15:00", "polarity": "affirmative"}, 0, "15:00", "16:00", "時田"),
    ("やっぱり15時からにしてください", {"time": "15:00"}, 0, "15:00", "16:00", "時田"),
    ("14時は予定があるので15時でお願いします", {"time": "15:00"}, 0, "15:00", "16:00", "時田"),
    ("いいえ、15時でお願いします", {"time": "15:00", "polarity": "negative"}, 0, "15:00", "16:00", "時田"),
    ("15時でもいいですか？", {"time": "15:00", "polarity": "affirmative"}, 0, "15:00", "16:00", "時田"),
    ("15時は空いてますか？", {"intent": "question", "time": "15:00", "question_category": "availability"},
     0, "15:00", "16:00", "時田"),
    ("15時から30分でお願いします", {"time": "15:00", "duration_minutes": 30}, 0, "15:00", "15:30", "時田"),
    ("{next}でお願いします", {"date": "next"}, 1, "14:00", "15:00", "時田"),
    ("{next}の15時でお願いします", {"date": "next", "time": "15:00"}, 1, "15:00", "16:00", "時田"),
    ("上田先生でお願いします", {"practitioner": "上田"}, 0, "14:00", "15:00", "上田"),
    ("上田先生の15時でお願いします", {"practitioner": "上田", "time": "15:00"}, 0, "15:00", "16:00", "上田"),
])
async def test_a_different_wish_while_confirming_the_picked_slot_is_confirmed_anew(
    text, parsed, shift, begin, finish, name
):
    """違う日時・担当・分数は、言われたところだけ差し替えて確認し直す。予約は新しい内容の「はい」で入る（A06・A07・A20・A47・A59・D13）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        wanted = day + timedelta(days=shift)
        uid, patient_id, _ = await _ready(sessions, ids)
        before = len(await _reservations(sessions, patient_id))
        await _pick_14(sessions, uid, day)
        parse = {"intent": "new", **parsed}
        if parse.get("date") == "next":
            parse["date"] = wanted.isoformat()
        sent, _ = await say(sessions, uid, text.format(next=_md(wanted)), parse)
        state = await _state(sessions, uid)
        held = len(await _reservations(sessions, patient_id))
        done, _ = await press(sessions, uid, sent, "はい")
        rows = await _reservations(sessions, patient_id)

    body = _text(sent)
    assert _is_confirmation(sent), body
    for piece in (_label(wanted), begin, finish, name):
        assert piece in body, f"「{piece}」が無い: {body}"
    assert not state["draft"].get(_UNCLEAR)
    assert held == before, "「はい」の前に予約が入った"
    assert len(rows) == before + 1, _text(done)
    booked = max(rows, key=lambda row: row.id)
    start, end = booked.start_time.astimezone(JST), booked.end_time.astimezone(JST)
    assert (start.date(), start.strftime("%H:%M"), end.strftime("%H:%M")) == (wanted, begin, finish)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,parsed,menu,finish", [
    ("保険診療でお願いします", {"menu_name": "保険診療", "menu_hint": "保険診療", "polarity": "affirmative"}, "保険診療", "14:15"),
    ("保険延長40分にしてください", {"menu_name": "保険延長", "duration_minutes": 40}, "保険延長", "14:40"),
])
async def test_a_different_menu_while_confirming_the_picked_slot_never_books_the_old_one(text, parsed, menu, finish):
    """違うメニューの「お願いします」で、前のメニューの予約を作らない。新しいメニューで確認し直す（A22・D8・D13）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, _ = await _ready(sessions, ids)
        before = len(await _reservations(sessions, patient_id))
        await _pick_14(sessions, uid, day)
        sent, _ = await say(sessions, uid, text, {"intent": "new", **parsed})
        rows = await _reservations(sessions, patient_id)

    body = _text(sent)
    assert len(rows) == before, body
    assert _is_confirmation(sent), body
    for piece in (_label(day), "14:00", finish, "時田", menu):
        assert piece in body, f"「{piece}」が無い: {body}"


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["slot", "booking"])
async def test_a_time_of_day_while_confirming_shows_that_part_of_the_same_day(step):
    """時間帯だけの言い直しは、同じ日のその時間帯の空きを候補にする（A11）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, _ = await _ready(sessions, ids)
        before = len(await _reservations(sessions, patient_id))
        await (_pick_14 if step == "slot" else _confirm_14)(sessions, uid, day)
        sent, _ = await say(sessions, uid, "午前でお願いします", {"intent": "new", "time": "10:00", "polarity": "affirmative"})
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    offered = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    assert state["mode"] == "adjusting" and offered, _text(sent)
    assert {c["date"] for c in offered} == {day.isoformat()}
    assert all(c["start"] < "12:00" for c in offered), offered
    assert len(rows) == before


@pytest.mark.asyncio
async def test_asking_about_another_day_while_confirming_the_picked_slot_shows_that_day():
    """「◯日は空いてますか？」には、その日の空きを候補で答える（A35・D2）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        other = day + timedelta(days=1)
        uid, patient_id, _ = await _ready(sessions, ids)
        before = len(await _reservations(sessions, patient_id))
        await _pick_14(sessions, uid, day)
        sent, _ = await say(
            sessions, uid, f"{_md(other)}は空いてますか？",
            {"intent": "question", "date": other.isoformat(), "question_category": "availability"},
        )
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    offered = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    assert state["mode"] == "adjusting" and {c["date"] for c in offered} == {other.isoformat()}, _text(sent)
    assert len(rows) == before


@pytest.mark.asyncio
async def test_a_taken_time_while_confirming_the_picked_slot_says_so_and_offers_near_ones():
    """言い直した時刻が埋まっていれば、そのことを伝えてから近い枠を候補にする（D14・A07）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, menus = await _ready(sessions, ids)
        for who in ("tokita", "ueda"):
            await _reserve(sessions, None, ids[who], day, "17:00", 60, menus["muscle"], menus["self_pay_color"])
        await _pick_14(sessions, uid, day)
        sent, _ = await say(sessions, uid, "17時でお願いします", {"intent": "new", "time": "17:00"})
        state = await _state(sessions, uid)

    assert state["mode"] == "adjusting", _text(sent)
    assert "17:00" in _text(sent) and "空き" in _text(sent), _text(sent)
    assert all(c["start"] != "17:00" for c in state["draft"]["autopilot_offer"]["candidates"])


@pytest.mark.asyncio
@pytest.mark.parametrize("text,parsed", [
    ("15時から予定があります", {"intent": "new", "time": "15:00"}),
    ("15時に電話してもいいですか？", {"intent": "question", "time": "15:00", "polarity": "affirmative"}),
    ("17時までに終わりますか？", {"intent": "question", "time": "17:00"}),
])
async def test_a_time_that_is_not_a_wish_keeps_the_picked_slot(text, parsed):
    """断る理由・ついでの話・終わりの時刻は、頼んだ開始時刻ではない。選んだ枠の確認のまま（D19 と同じ見分け方）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, _ = await _ready(sessions, ids)
        before = len(await _reservations(sessions, patient_id))
        await _pick_14(sessions, uid, day)
        sent, _ = await say(sessions, uid, text, parsed)
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    assert state["mode"] == "autopilot_slot_confirm" and "14:00" in _text(sent), _text(sent)
    assert len(rows) == before


@pytest.mark.asyncio
async def test_repeating_the_picked_time_with_a_yes_still_books_it():
    """「はい、14時でお願いします」は、今までどおり予約になる（D13）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, _ = await _ready(sessions, ids)
        before = len(await _reservations(sessions, patient_id))
        await _pick_14(sessions, uid, day)
        sent, _ = await say(
            sessions, uid, "はい、14時でお願いします", {"intent": "new", "time": "14:00", "polarity": "affirmative"}
        )
        rows = await _reservations(sessions, patient_id)
    assert len(rows) == before + 1, _text(sent)


# ─── 最終確認中（P20） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("hint", [True, False])
@pytest.mark.parametrize("menu,minutes,text,hinted", [
    ("保険診療", 15, "自費診療でお願いします", "マッスルセラピー"),
    ("マッスルセラピー", 60, "保険でお願いします", "保険診療"),
])
async def test_the_other_side_while_confirming_never_books_the_old_menu(menu, minutes, text, hinted, hint):
    """保険診療の確認に「自費診療で」（その逆も）と返されたら、前のメニューの予約を作らない（A25・D8・D13）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, _ = await _ready(sessions, ids)
        before = len(await _reservations(sessions, patient_id))
        await _confirm_14(sessions, uid, day, menu, minutes)
        parsed = {"intent": "new", "polarity": "affirmative", **({"menu_name": hinted} if hint else {})}
        sent, _ = await say(sessions, uid, text, parsed)
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    assert len(rows) == before, _text(sent)
    assert _START_OVER not in _text(sent)
    assert state["draft"].get("menu_name") != menu, _text(sent)


# ─── 変更の確認中（P34） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text,parsed,shift,begin,finish", [
    ("17時でお願いします", {"time": "17:00", "polarity": "affirmative"}, 0, "17:00", "18:00"),
    ("いいえ、17時でお願いします", {"time": "17:00", "polarity": "negative"}, 0, "17:00", "18:00"),
    ("17時でもいいですか？", {"time": "17:00", "polarity": "affirmative"}, 0, "17:00", "18:00"),
    ("{next}でお願いします", {"date": "next"}, 1, "16:00", "17:00"),
    ("30分でお願いします", {"duration_minutes": 30}, 0, "16:00", "16:30"),
])
async def test_a_different_wish_while_confirming_a_change_is_added_to_the_change(text, parsed, shift, begin, finish):
    """今の変更に足して1つの変更にまとめ、確認し直す。予約は「はい」まで動かさない（P34 の A06・A07・A14・A47）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        wanted = day + timedelta(days=shift)
        uid, patient_id, menus = await _ready(sessions, ids)
        rid = await _change_to_16(sessions, ids, uid, patient_id, menus, day)
        parse = {"intent": "change", **parsed}
        if parse.get("date") == "next":
            parse["date"] = wanted.isoformat()
        sent, _ = await say(sessions, uid, text.format(next=_md(wanted)), parse)
        state = await _state(sessions, uid)
        held = await _reservation(sessions, rid)
        await press(sessions, uid, sent, "はい")
        moved = await _reservation(sessions, rid)

    body = _text(sent)
    assert _is_confirmation(sent), body
    for piece in (_label(wanted), begin, finish, "時田", "マッスルセラピー"):
        assert piece in body, f"「{piece}」が無い: {body}"
    assert not state["draft"].get(_UNCLEAR)
    assert held.start_time.astimezone(JST).strftime("%H:%M") == "14:00"
    start, end = moved.start_time.astimezone(JST), moved.end_time.astimezone(JST)
    assert (start.date(), start.strftime("%H:%M"), end.strftime("%H:%M")) == (wanted, begin, finish)


@pytest.mark.asyncio
async def test_a_different_menu_while_confirming_a_change_keeps_the_time():
    """変更の確認中の「保険延長でお願いします」：前の内容で変えず、メニューを足して確認し直す。時間は変えない（P34 の A22）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        rid = await _change_to_16(sessions, ids, uid, patient_id, menus, day)
        sent, _ = await say(
            sessions, uid, "保険延長でお願いします",
            {"intent": "change", "menu_name": "保険延長", "polarity": "affirmative"},
        )
        held = await _reservation(sessions, rid)

    body = _text(sent)
    assert held.start_time.astimezone(JST).strftime("%H:%M") == "14:00", body
    assert _is_confirmation(sent), body
    for piece in ("16:00", "17:00", "保険延長", "時田"):
        assert piece in body, f"「{piece}」が無い: {body}"


@pytest.mark.asyncio
async def test_a_time_of_day_while_confirming_a_change_shows_that_part_of_the_day():
    """変更の確認中の「午前でお願いします」：確認中の日の午前の空きを候補にする（P34 の A11）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        rid = await _change_to_16(sessions, ids, uid, patient_id, menus, day)
        sent, _ = await say(
            sessions, uid, "午前でお願いします", {"intent": "change", "time": "10:00", "polarity": "affirmative"}
        )
        state = await _state(sessions, uid)
        held = await _reservation(sessions, rid)

    offered = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    assert offered and all(c["date"] == day.isoformat() and c["start"] < "12:00" for c in offered), _text(sent)
    assert held.start_time.astimezone(JST).strftime("%H:%M") == "14:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("text,parsed,begin", [
    ("上田先生でお願いします", {"practitioner": "上田", "polarity": "affirmative"}, "16:00"),
    ("上田先生の17時でお願いします", {"practitioner": "上田", "time": "17:00"}, "17:00"),
])
async def test_naming_another_practitioner_while_confirming_a_change_is_added_to_the_change(text, parsed, begin):
    """言われた担当がその日時に空いていれば、担当を足して確認し直す（P34 の A20・D10）。前は 9:00 からの候補に戻っていた。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        rid = await _change_to_16(sessions, ids, uid, patient_id, menus, day)
        sent, _ = await say(sessions, uid, text, {"intent": "change", **parsed})
        held = await _reservation(sessions, rid)
        await press(sessions, uid, sent, "はい")
        moved = await _reservation(sessions, rid)

    assert _is_confirmation(sent) and begin in _text(sent) and "上田" in _text(sent), _text(sent)
    assert held.practitioner_id == ids["tokita"]
    assert (moved.practitioner_id, moved.start_time.astimezone(JST).strftime("%H:%M")) == (ids["ueda"], begin)


@pytest.mark.asyncio
async def test_naming_a_busy_practitioner_while_confirming_a_change_says_who_is_not_free():
    """言われた担当がその日時に空いていなければ、だれが空いていないかを伝えて近い枠を出す（P34 の A20・D14）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        other, other_id = await _patient(sessions)
        await _reserve(sessions, other_id, ids["ueda"], day, "16:00", 60, menus["muscle"], menus["self_pay_color"])
        rid = await _change_to_16(sessions, ids, uid, patient_id, menus, day)
        sent, _ = await say(sessions, uid, "上田先生でお願いします", {"intent": "change", "practitioner": "上田"})
        held = await _reservation(sessions, rid)

    body = _text(sent)
    assert not _is_confirmation(sent) and "上田" in body and "16:00" in body and "空き" in body, body
    # 探していない今の担当（時田）まで「空きがございませんでした」と言わない（空いているので事実と違う）
    assert "ご希望の条件では空きがございませんでした" not in body, body
    assert held.practitioner_id == ids["tokita"] and held.start_time.astimezone(JST).strftime("%H:%M") == "14:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["slot", "change"])
async def test_naming_the_shown_practitioner_keeps_the_confirmation(step):
    """確認に出ている担当をあらためて言われても、候補に戻さず同じ確認を続ける。分からない返事にも数えない（D8・D13・Q30）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        if step == "slot":
            await _pick_14(sessions, uid, day)
        else:
            await _change_to_16(sessions, ids, uid, patient_id, menus, day)
        shown = "14:00〜15:00" if step == "slot" else "16:00〜17:00"
        for _ in range(3):
            sent, _n = await say(
                sessions, uid, "はい、時田先生でお願いします",
                {"intent": "new" if step == "slot" else "change", "practitioner": "時田", "polarity": "affirmative"},
            )
            assert _is_confirmation(sent) and shown in _text(sent) and _START_OVER not in _text(sent), _text(sent)
        state = await _state(sessions, uid)

    assert not state["draft"].get(_UNCLEAR)


@pytest.mark.asyncio
async def test_the_offer_after_changing_the_practitioner_does_not_say_the_old_one_is_full():
    """変更先の担当を上田に替えたあとの「午前で」：上田の午前の枠を出し、探していない時田を「空きが無い」と言わない（D14・A20）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        await _change_to_16(sessions, ids, uid, patient_id, menus, day)
        await say(sessions, uid, "上田先生でお願いします", {"intent": "change", "practitioner": "上田"})
        sent, _ = await say(sessions, uid, "午前でお願いします", {"intent": "change", "time": "10:00"})
        state = await _state(sessions, uid)

    offered = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    assert offered and all(c["practitioner_id"] == ids["ueda"] and c["start"] < "12:00" for c in offered), _text(sent)
    assert "空きがございませんでした" not in _text(sent), _text(sent)
