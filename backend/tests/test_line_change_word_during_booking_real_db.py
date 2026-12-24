"""LINE自動予約：新しい予約を作っている途中の「変更」の言葉（Q41・オーナー 2026-12-19）。旅 J28。

決めごと：
  - 日時・分数・メニュー・担当がついた「変更」（「16時に変更して」「保険診療で40分に変えてください」）は、
    今作っている新しい予約の言い直し。すでにある予約は動かさない（予約が1件も無い人も同じ。電話にしない）
  - すでにある予約を元の日時で指しているとき（「8/20の10時の予約を8/22に変えたい」）は、その予約の変更
  - 何を変えるか言わない「変更したい」だけは、予約がある人には内容を覚えたまま［新しく予約する］［予約を変更する］で聞き、
    予約が1件も無い人には何を変えたいかを聞く（電話にしない）。予約は動かさない
"""
from __future__ import annotations

import pytest

from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import UEDA, _buttons, _day, _patient, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_e2e_findings_real_db import _usual_patient
from tests.test_line_menu_real_db import _reservations


def _labels(sent) -> list[str]:
    return [str(b.get("label")) for b in _buttons(sent)]


async def _with_reservation_and_new_draft(sessions, ids):
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    existing_day = _day(3)
    rid = await _reserve(sessions, patient_id, ids["tokita"], existing_day, "11:00", 60, menus["muscle"], menus["self_pay_color"])
    new_day = _day(9)
    asked, _ = await say(sessions, uid, f"{new_day.month}/{new_day.day}の15時から予約したいです",
                         {"intent": "new", "date": new_day.isoformat(), "time": "15:00"})
    assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm"
    return uid, patient_id, rid, existing_day, new_day, asked


@pytest.mark.asyncio
async def test_a_dated_change_word_restates_the_new_booking_and_leaves_the_existing_reservation():
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, _existing_day, new_day, _asked = await _with_reservation_and_new_draft(sessions, ids)
        before = await _get(sessions, rid)
        sent, _ = await say(sessions, uid, "16時に変更してください",
                            {"intent": "change", "time": "16:00"})
        state = await _state(sessions, uid)
        after = await _get(sessions, rid)

    assert (before.start_time, before.end_time, before.practitioner_id) == (after.start_time, after.end_time, after.practitioner_id)
    assert state["mode"] == "autopilot_booking_confirm", state["mode"]
    assert state["draft"].get("time") == "16:00" and state["draft"].get("date") == new_day.isoformat(), state["draft"]
    assert "16:00" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_a_change_word_with_minutes_restates_the_new_booking():
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, _existing_day, _new_day, _asked = await _with_reservation_and_new_draft(sessions, ids)
        before = await _get(sessions, rid)
        sent, _ = await say(sessions, uid, "40分に変更してください", {"intent": "change", "duration_minutes": 40})
        state = await _state(sessions, uid)
        after = await _get(sessions, rid)

    assert (before.start_time, before.end_time) == (after.start_time, after.end_time)
    assert state["mode"].startswith("autopilot_booking") or state["mode"] == "adjusting", state["mode"]
    assert state["draft"].get("duration_minutes") == 40, state["draft"]


@pytest.mark.asyncio
async def test_naming_the_existing_reservation_by_its_original_time_changes_that_reservation():
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, existing_day, new_day, _asked = await _with_reservation_and_new_draft(sessions, ids)
        before = await _get(sessions, rid)
        sent, _ = await say(
            sessions, uid, f"{existing_day.month}/{existing_day.day}の11時の予約を{new_day.month}/{new_day.day}の16時に変えたいです",
            {"intent": "change", "current_date": existing_day.isoformat(), "current_time": "11:00",
             "date": new_day.isoformat(), "time": "16:00"},
        )
        state = await _state(sessions, uid)
        after = await _get(sessions, rid)

    assert state["mode"].startswith("autopilot_change"), state["mode"]
    assert (before.start_time, before.end_time) == (after.start_time, after.end_time), "確認の前に予約が動いた"


@pytest.mark.asyncio
async def test_a_bare_change_word_with_a_reservation_asks_new_or_change_and_keeps_the_draft():
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, _existing_day, _new_day, asked = await _with_reservation_and_new_draft(sessions, ids)
        mid = await _state(sessions, uid)
        before = await _get(sessions, rid)
        sent, _ = await say(sessions, uid, "変更したいです", {"intent": "change"})
        state = await _state(sessions, uid)
        after = await _get(sessions, rid)

        assert _labels(sent) == ["新しく予約する", "予約を変更する"], _labels(sent)
        assert state["mode"] == mid["mode"] and state["draft"] == mid["draft"], "聞いただけで下書きを動かした"
        assert (before.start_time, before.end_time) == (after.start_time, after.end_time)

        # ［新しく予約する］：内容を覚えたまま、さっきの確認に戻る
        again, _ = await press(sessions, uid, sent, "新しく予約する")
        kept = await _state(sessions, uid)
        assert kept["draft"] == mid["draft"], "［新しく予約する］で下書きを捨てた"
        assert "15:00" in _text(again), _text(again)


@pytest.mark.asyncio
async def test_a_bare_change_word_then_change_button_starts_the_change_of_the_existing_reservation():
    async with clinic() as (sessions, ids):
        uid, patient_id, rid, _existing_day, _new_day, _asked = await _with_reservation_and_new_draft(sessions, ids)
        sent, _ = await say(sessions, uid, "変更したいです", {"intent": "change"})
        await press(sessions, uid, sent, "予約を変更する")
        state = await _state(sessions, uid)

    assert state["mode"].startswith("autopilot_change"), state["mode"]


def _filled_in(existing_day, **said) -> dict:
    """本人が元の日時を言っていない文に、AI がすでにある予約の日時を補った読み取り（取消では 2026-12-25 に本物の Gemini で出た）。"""
    return {"intent": "change", "current_date": existing_day.isoformat(), "current_time": "11:00", **said}


@pytest.mark.asyncio
async def test_a_change_word_restates_the_new_booking_even_if_the_ai_fills_in_the_existing_time():
    """「16時に変更してください」は、AI が1件目の日時を補っても、作っている途中の予約の言い直し（Q41）。1件目の変更へ進まない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _rid, existing_day, new_day, _asked = await _with_reservation_and_new_draft(sessions, ids)
        sent, _ = await say(sessions, uid, "16時に変更してください", _filled_in(existing_day, time="16:00"))
        clock = await _state(sessions, uid)
        assert clock["mode"] == "autopilot_booking_confirm", clock["mode"]
        assert (clock["draft"].get("date"), clock["draft"].get("time")) == (new_day.isoformat(), "16:00"), clock["draft"]

        await say(sessions, uid, "こっちの予約を40分に変更してください", _filled_in(existing_day, duration_minutes=40))
        minutes = await _state(sessions, uid)
        assert not minutes["mode"].startswith("autopilot_change"), minutes["mode"]
        assert minutes["draft"].get("duration_minutes") == 40, minutes["draft"]


@pytest.mark.asyncio
async def test_a_bare_change_word_asks_which_even_if_the_ai_fills_in_the_existing_time():
    """「変更したいです」だけなら、AI が1件目の日時を補っても、［新しく予約する］［予約を変更する］で聞く（Q41）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _rid, existing_day, _new_day, _asked = await _with_reservation_and_new_draft(sessions, ids)
        mid = await _state(sessions, uid)
        sent, _ = await say(sessions, uid, "変更したいです", _filled_in(existing_day))
        state = await _state(sessions, uid)

    assert _labels(sent) == ["新しく予約する", "予約を変更する"], _labels(sent)
    assert state["mode"] == mid["mode"] and state["draft"] == mid["draft"]


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["11時の予約を16時に変更してください", "前の予約を16時に変更してください", "11時を16時に変更してください"])
async def test_pointing_at_the_existing_reservation_still_changes_it(words):
    """元の時刻や「前の予約」で指していれば、日付を言わなくても、すでにある予約の変更（Q20・Q41）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, rid, existing_day, _new_day, _asked = await _with_reservation_and_new_draft(sessions, ids)
        await say(sessions, uid, words, _filled_in(existing_day, time="16:00"))
        state = await _state(sessions, uid)

    assert state["mode"].startswith("autopilot_change"), state["mode"]
    assert state["draft"].get("autopilot_change_reservation_id") == rid


@pytest.mark.asyncio
async def test_a_bare_change_word_without_any_reservation_asks_what_to_change_not_the_phone():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        new_day = _day(9)
        await say(sessions, uid, f"{new_day.month}/{new_day.day}の15時から予約したいです",
                  {"intent": "new", "date": new_day.isoformat(), "time": "15:00"})
        mid = await _state(sessions, uid)
        sent, _ = await say(sessions, uid, "変更したいです", {"intent": "change"})
        state = await _state(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert "お電話" not in _text(sent) and "やり直" not in _text(sent), _text(sent)
    assert "変更" in _text(sent) or "変え" in _text(sent), _text(sent)
    assert state["mode"] == mid["mode"] and state["draft"] == mid["draft"]
    assert booked == []


@pytest.mark.asyncio
async def test_all_in_one_restatements_keep_each_other_intact():
    """旅 J28：担当・メニュー・分数・時刻を確定の前に次々言い直しても、最後の言い直しが全部の項目に残る。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, _menus = await _usual_patient(sessions, ids)
        await say(sessions, uid, f"{day.month}/{day.day}の11時から上田先生で予約したいです",
                  {"intent": "new", "time": "11:00", "practitioner": UEDA, "date": day.isoformat()})
        await say(sessions, uid, "院長先生がいいです", {"intent": "new"})
        assert (await _state(sessions, uid))["draft"].get("practitioner_id") == ids["tokita"]
        await say(sessions, uid, "保険診療で40分に変えてください",
                  {"intent": "new", "menu_name": "保険診療", "duration_minutes": 40})
        draft = (await _state(sessions, uid))["draft"]
        assert draft.get("practitioner_id") == ids["tokita"], draft
        assert draft.get("duration_minutes") == 40, draft
        await say(sessions, uid, "やっぱり12時からにしたいです", {"intent": "new", "time": "12:00"})
        draft = (await _state(sessions, uid))["draft"]
        assert draft.get("practitioner_id") == ids["tokita"] and draft.get("duration_minutes") == 40, draft
        assert draft.get("date") == day.isoformat() and draft.get("time") == "12:00", draft
        assert await _reservations(sessions, patient_id) == [], "［はい］の前に予約表が動いた（K18）"
