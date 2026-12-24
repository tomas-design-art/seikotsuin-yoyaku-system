"""LINE自動予約：変更の話で、本人が言っていない日付を AI が補っても、予約の日を動かさない（正解 E4・Q21）を、本物の PostgreSQL で固定する。

きっかけ＝2026-12-25 の本物の Gemini でのテスト（旅 J131）。明日 10:00 の予約の変更で「15時でお願いします」と言われたとき、
AI が date に今日を返した回だけ、今日の 15:00 への変更の確認が出た。変更の始めは「話している日」が下書きに無く、
言っていない日付を捨てる守り（keep_unsaid_values）が効いていなかった。
"""
from __future__ import annotations

import pytest

from app.api import line as line_api
from app.utils.datetime_jst import JST, now_jst
from tests.test_line_change_cancel_real_db import (
    YES,
    _at,
    _book,
    _buttons,
    _day,
    _patient,
    _reservation,
    _set_state,
    _state,
    clinic,
    send,
    tap,
)
from tests.test_line_clinic_faq_real_db import _in_scene, _reservations


def _with_today(at: str = "15:00", **extra) -> dict:
    """本物の Gemini が返した形：時刻だけの文に、今日の日付を補っている。"""
    return {"intent": "new", "date": now_jst().date().isoformat(), "time": at, "polarity": "affirmative", **extra}


async def _pressed_yes(sessions, uid: str, reservation_id: int):
    state = await _state(sessions, uid)
    assert state["mode"] == "autopilot_change_confirm", state["mode"]
    await send(sessions, uid, "はい", YES)
    return (await _reservation(sessions, reservation_id)).start_time.astimezone(JST)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["15時でお願いします", "15時がいいです", "午後3時にしてください"])
async def test_a_time_only_answer_moves_the_time_on_the_day_of_the_reservation(words):
    """［予約を変更する］のあとの、時刻だけの返事（旅 J131）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        booked = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        await send(sessions, uid, "予約を変更したいです", {"intent": "change"})

        await send(sessions, uid, words, _with_today())
        moved = await _pressed_yes(sessions, uid, booked)

    assert moved == _at(day, "15:00")


@pytest.mark.asyncio
async def test_the_first_message_with_only_a_time_also_keeps_the_day():
    """はじめの1通で「予約を15時に変更したいです」。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        booked = await _book(sessions, patient_id, ids["tokita"], day, "10:00")

        await send(sessions, uid, "予約を15時に変更したいです", _with_today(intent="change"))
        moved = await _pressed_yes(sessions, uid, booked)

    assert moved == _at(day, "15:00")


@pytest.mark.asyncio
async def test_the_time_remembered_while_choosing_the_reservation_has_no_day():
    """予約が2件ある人。どの予約かを選んだあと、覚えていた時刻は、選んだ予約の日のこととして進む（Q31）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        first = await _book(sessions, patient_id, ids["tokita"], _day(3), "10:00")
        await _book(sessions, patient_id, ids["tokita"], _day(5), "10:00")

        sent = await send(sessions, uid, "予約を15時に変更したいです", _with_today(intent="change"))
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_select"
        await tap(sessions, uid, _buttons(sent)[0]["data"])
        moved = await _pressed_yes(sessions, uid, first)

    assert moved == _at(_day(3), "15:00")


@pytest.mark.asyncio
async def test_a_new_time_while_confirming_a_change_keeps_the_day_being_confirmed():
    """別の日への変更を確認している途中の「やっぱり16時で」は、確認に出している日のまま。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        booked = await _book(sessions, patient_id, ids["tokita"], _day(3), "10:00")
        await send(sessions, uid, "予約を変更したいです", {"intent": "change"})
        other = _day(5)
        await send(
            sessions, uid, f"{other.month}/{other.day}の15時でお願いします", {"date": other.isoformat(), "time": "15:00"}
        )

        await send(sessions, uid, "やっぱり16時でお願いします", _with_today("16:00"))
        moved = await _pressed_yes(sessions, uid, booked)

    assert moved == _at(other, "16:00")


@pytest.mark.parametrize("draft", [{"autopilot_change_reservation_id": 1}, {}])
@pytest.mark.parametrize("words", ["15時に変更でお願いします", "午後に変えたいです"])
def test_an_unsaid_day_is_dropped_while_changing(draft, words):
    read = line_api.keep_unsaid_values(words, _with_today(intent="change"), draft)
    assert read["date"] is None and read["time"] == "15:00"


@pytest.mark.parametrize("words", [
    "今日の15時に変更できますか？", "明日の15時に変えてください", "12/28に変更したいです", "来週に変えたいです", "金曜に変更で",
    "このあとに変更できますか？", "クリスマスに変更したいです", "イブに変えてください", "大晦日に変更できますか？", "お正月明けに変更したい",
    # 今の予約の日から数えた言い方（「次の日」を日の言葉と数えず、AI の日付を捨てていた）
    "次の日に変えたいです", "その次の日にしてください", "前の日に変更できますか", "前日に変えたい", "1日早くしてください", "一日後ろにずらしたい",
    "数日後に変えたいです", "あくる日に変えてください", "翌朝に変更したいです", "翌週に変えて", "来年に変更したいです", "年明けに変えたい",
    "休み明けに変えたい", "冬休みに変更したいです", "成人の日に変えてください", "別日に変更したい", "違う日に変えたいです", "もっと早い日に変えたい",
])
def test_a_day_said_in_words_is_kept_while_changing(words):
    read = line_api.keep_unsaid_values(words, _with_today(intent="change"), {"autopilot_change_reservation_id": 1})
    assert read["date"] == now_jst().date().isoformat()


@pytest.mark.parametrize("words", [
    "次の予約を15時に変更したいです", "前の予約を15時に変えたい", "前と同じ15時に変更で", "この前お願いした予約を15時に変更してください",
])
def test_next_or_last_that_is_not_about_a_day_does_not_count_as_a_day(words):
    """「次の予約」「前と同じ」は日のことではない。言っていない日付は、今までどおり捨てる。"""
    read = line_api.keep_unsaid_values(words, _with_today(intent="change"), {"autopilot_change_reservation_id": 1})
    assert read["date"] is None


def test_a_new_booking_with_no_day_being_discussed_still_uses_the_ai_date():
    """新しい予約のはじめの「15時に行けますか？」は、今までどおり AI の読みを使う（変更のときだけの決めごと）。"""
    read = line_api.keep_unsaid_values("15時に行けますか？", _with_today(), {})
    assert read["date"] == now_jst().date().isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["やっぱり翌日でお願いします", "やっぱり次の日でお願いします", "その次の日にできますか？", "前の日に変えてください"])
@pytest.mark.parametrize("scene, intent", [("booking", "new"), ("usual", "new"), ("change_confirm", "change")])
async def test_the_next_day_said_at_a_confirmation_moves_to_that_day(scene, intent, words):
    """確認の途中の「翌日で」「次の日で」。前の日のまま確認を出し直すと、「はい」で違う日の話が進む（正解 D8・D13）。

    「いつもの内容でよろしいですか」の確認には日付が出ないので、患者は日が変わっていないことに気づけない。
    """
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _in_scene(sessions, ids, scene)
        sent = await send(sessions, uid, words, {"intent": intent, "date": _day(10).isoformat()})
        if scene == "usual":
            assert (await _state(sessions, uid))["draft"]["date"] == _day(10).isoformat()
            return
        await send(sessions, uid, "はい", YES)
        days = [r.start_time.astimezone(JST).date() for r in await _reservations(sessions, patient_id)]

    assert days == [_day(10)], sent
