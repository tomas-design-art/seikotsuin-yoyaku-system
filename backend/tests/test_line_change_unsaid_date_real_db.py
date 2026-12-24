"""LINE自動予約：変更の話で、本人が言っていない日付を AI が補っても、予約の日を動かさない（正解 E4・Q21）を、本物の PostgreSQL で固定する。

きっかけ＝2026-12-25 の本物の Gemini でのテスト（旅 J131）。明日 10:00 の予約の変更で「15時でお願いします」と言われたとき、
AI が date に今日を返した回だけ、今日の 15:00 への変更の確認が出た。変更の始めは「話している日」が下書きに無く、
言っていない日付を捨てる守り（keep_unsaid_values）が効いていなかった。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import holidays
import pytest

from app.api import line as line_api
from app.models.patient import Patient
from app.services.said_next_day import day_next_to
from app.utils.datetime_jst import JST, now_jst
from tests import test_line_clinic_faq_real_db as clinic_faq_tests
from tests import test_line_non_text_events_real_db as non_text_tests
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
from tests.test_line_clinic_faq_real_db import _in_scene, _reservations, _with_a_booking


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


@pytest.fixture
def day_between_open_days(monkeypatch) -> date:
    """前後の日も祝日でない日を、確認に出す日・今の予約の日にする（祝日は休診なので、流す日によって結果が変わってしまう）。"""
    japan, day = holidays.Japan(), _day()
    while any(day + timedelta(days=n) in japan for n in (-1, 0, 1, 2)):
        day += timedelta(days=1)
    for scenes in (clinic_faq_tests, non_text_tests):
        monkeypatch.setattr(scenes, "_day", lambda offset=5: day)
    return day


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["やっぱり翌日でお願いします", "やっぱり次の日でお願いします", "その次の日にできますか？", "前の日に変えてください"])
@pytest.mark.parametrize("scene, intent", [("booking", "new"), ("usual", "new"), ("change_confirm", "change")])
async def test_the_next_day_said_at_a_confirmation_moves_to_that_day(day_between_open_days, scene, intent, words):
    """確認の途中の「翌日で」「次の日で」。前の日のまま確認を出し直すと、「はい」で違う日の話が進む（正解 D8・D13）。

    「いつもの内容でよろしいですか」の確認には日付が出ないので、患者は日が変わっていないことに気づけない。
    """
    expected = day_between_open_days + timedelta(days=-1 if "前の日" in words else 1)
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _in_scene(sessions, ids, scene)
        # 本物の AI は「次の日」を今日から数えて、明日を返した（旅 Q45）
        tomorrow = (now_jst().date() + timedelta(days=1)).isoformat()
        sent = await send(sessions, uid, words, {"intent": intent, "date": tomorrow, "constraints": ["ref_practitioner:previous"]})
        if scene == "usual":
            assert (await _state(sessions, uid))["draft"]["date"] == expected.isoformat(), sent
            return
        await send(sessions, uid, "はい", YES)
        days = [r.start_time.astimezone(JST).date() for r in await _reservations(sessions, patient_id)]

    assert days == [expected], sent


@pytest.mark.asyncio
@pytest.mark.parametrize("words, days", [("予約を次の日に変更したいです", 1), ("翌日の15時に変更できますか？", 1), ("予約を前の日に変えたいです", -1)])
async def test_the_next_day_in_the_first_message_counts_from_the_booking(day_between_open_days, words, days):
    """はじめの1通の「次の日に変更したい」は、今の予約の日から数える。今日からではない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _with_a_booking(sessions, ids)
        tomorrow = (now_jst().date() + timedelta(days=1)).isoformat()
        sent = await send(sessions, uid, words, {"intent": "change", "date": tomorrow, "time": "15:00" if "15時" in words else None})

    day = day_between_open_days + timedelta(days=days)
    assert f"{day.month}/{day.day}(" in " ".join(m.get("text") or "" for m in sent), sent


@pytest.mark.asyncio
async def test_the_next_day_counts_from_the_day_on_the_change_confirmation(day_between_open_days):
    """変更の確認に別の日を出しているときの「次の日で」は、出している日から数える。今の予約の日からではない。"""
    proposed = day_between_open_days + timedelta(days=1)
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _in_scene(sessions, ids, "change")
        await send(sessions, uid, f"{proposed.month}/{proposed.day}の15時でお願いします", {"intent": "change", "date": proposed.isoformat(), "time": "15:00"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm"
        sent = await send(sessions, uid, "やっぱり次の日でお願いします", {"intent": "change", "date": proposed.isoformat()})
        await send(sessions, uid, "はい", YES)
        days = [r.start_time.astimezone(JST).date() for r in await _reservations(sessions, patient_id)]

    assert days == [proposed + timedelta(days=1)], sent


@pytest.mark.parametrize("draft, expected", [
    # 変更の確認・選んだ枠の確認は、その前に見せていた候補や下書きの日より先に見る
    ({"autopilot_change_start_time_iso": "2026-12-20T15:00:00+09:00", "autopilot_offer": {"candidates": [{"date": "2026-12-17"}]}}, "2026-12-21"),
    ({"date": "2026-12-17", "autopilot_picked_slot": {"date": "2026-12-20", "start": "15:00"}}, "2026-12-21"),
    ({"date": "2026-12-17", "autopilot_picked_slot": {}}, "2026-12-18"),
    ({"autopilot_offer": {"candidates": [{"date": "2026-12-17"}]}}, "2026-12-18"),
    ({}, "2026-12-16"),
])
@pytest.mark.asyncio
async def test_the_next_day_is_counted_from_the_day_shown_last(monkeypatch, draft, expected):
    monkeypatch.setattr(line_api, "now_jst", lambda: datetime(2026, 12, 15, 20, 0, tzinfo=JST))
    read = {"intent": "new", "date": "2026-12-16"}
    settled = await line_api._settle_next_day(None, "やっぱり次の日でお願いします", read, draft, None)
    assert settled["date"] == expected


@pytest.mark.asyncio
async def test_the_next_day_in_a_new_booking_is_not_counted_from_an_existing_booking(day_between_open_days):
    """新しい予約のはじめの「翌日で」は、数える元の日が無い。今ある予約の日から数えず、AI の読み取りのまま。"""
    async with clinic() as (sessions, ids):
        _uid, patient_id, _ = await _with_a_booking(sessions, ids)
        async with sessions() as db:
            patient = await db.get(Patient, patient_id)
            read = {"intent": "new", "date": "2026-12-26"}
            settled = await line_api._settle_next_day(db, "翌日の15時で予約したいです", dict(read), None, patient)

    assert settled == read


THE_20TH, THE_17TH = date(2026, 12, 20), date(2026, 12, 17)


def _counted(words: str, *, discussed: date | None = THE_20TH, today: date = date(2026, 12, 16)) -> date | None:
    return day_next_to(words, discussed=discussed, named_booking=THE_17TH, today=today, says_a_date=line_api._says_a_date)


@pytest.mark.parametrize("words, expected", [
    ("翌日で", 21), ("やっぱり次の日でお願いします", 21), ("その次の日にできますか？", 21), ("つぎの日の15時は空いてますか", 21), ("次の日は空いてますか？", 21),
    ("次の日の同じ時間で", 21), ("翌日15時でお願いします", 21), ("翌日を希望します", 21), ("次の日。", 21), ("明くる日に変えてください", 21),
    ("次の日に、15時でお願いします", 21), ("翌日に延期できますか", 21), ("次の日に行きたいです", 21), ("次の日に空きはありますか", 21), ("翌日に", 21),
    ("翌々日でお願いします", 22), ("次の次の日にしてください", 22), ("前の日に変更できますか", 19), ("前日の午後で", 19),
    ("17日の予約を次の日に変更したいです", 18), ("明日の予約を翌日にずらせますか", 18),
])
def test_the_next_day_is_counted_from_the_day_being_discussed(words, expected):
    assert _counted(words) == date(2026, 12, expected)


@pytest.mark.parametrize("words", [
    "次の日が早いので、もっと早い時間でお願いします", "翌日仕事なので15時で", "次の日に用事があるので早めで", "次の日も15時でお願いします", "次の日は仕事です",
    "次の日に連絡します", "前日にお酒を飲んでも大丈夫ですか？", "前の日に来たばかりなので、早めでお願いします",
    "23日の次の日でお願いします", "明日の次の日で", "17日の予約を23日の次の日に変更したいです", "次の日か25日で", "クリスマスの翌日で",
    "次の日程を教えてください", "次の日時で", "次の予約を15時に変更したい", "前と同じ時間で", "前日までに連絡します", "明日でお願いします",
])
def test_the_next_day_is_not_counted_when_it_is_not_the_wish(words):
    """理由・足す言い方・ほかの日付がある文は、今までどおり AI の読み取りのまま。"""
    assert _counted(words) is None


def test_the_next_day_is_not_counted_without_a_day_or_into_the_past():
    assert _counted("翌日で", discussed=None) is None
    assert _counted("前の日で", discussed=date(2026, 12, 16)) is None
