"""本番の複製での通しのテスト（2026-12-14）で見つかった動きを、本物の PostgreSQL と実際の処理で固定する。

通しのテストは本物の Gemini を使う。今までのテストは AI の読み取りを「正しく読めた値」に差し替えていたので、
AI が別の読み方をしたときにプログラムがどう進むかを確かめていなかった。ここでは本物の Gemini が実際に返した
読み取り（intent など）をそのまま渡す。

- いつもの の確認の途中で日付を言い直したのに、［はい］の後に前の日で進んだ（正解 D4・E4 の考え方・H1）
- 「12/17の11時から10分だけ」が、いつもの の確認で60分と出て、60分の予約になった（正解 X6'・C8 ①）
- いつもの の確認の途中・前に担当を名指ししても、［はい］で いつもの の担当に戻った（正解 C4）
- 予約が1件ある人の「施術時間を30分にしてほしいです」を AI が新しい予約と読み、日時を聞き返した（正解 F6）
"""
from __future__ import annotations

import pytest

from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import (
    UEDA,
    _at,
    _day,
    _patient,
    _state,
    clinic,
    send,
    tap,
)
from tests.test_line_menu_real_db import _reservations, _set_usual

USUAL_YES = "action=confirm&form=usual&answer=yes"


def _text(sent: list[dict]) -> str:
    return "\n".join(str(message.get("text") or "") for message in sent)


async def _usual_patient(sessions, ids) -> tuple[str, int, dict]:
    """いつもの＝マッスルセラピー60分・時田 の人（本番で自動予約が有効な人と同じ作り）。"""
    menus = await _setup(sessions)
    uid, patient_id = await _patient(sessions)
    await _set_usual(sessions, patient_id, menus["muscle"], 60)
    async with sessions() as db:
        from sqlalchemy import select

        from app.models.patient import Patient

        patient = (await db.execute(select(Patient).where(Patient.id == patient_id))).scalar_one()
        patient.preferred_practitioner_id = ids["tokita"]
        await db.commit()
    return uid, patient_id, menus


# ─── いつもの の確認の途中で日付を言い直す ───


@pytest.mark.asyncio
async def test_a_date_restated_during_the_usual_confirm_is_used_after_yes():
    async with clinic() as (sessions, ids):
        first, second = _day(5), _day(7)
        uid, _patient_id, _menus = await _usual_patient(sessions, ids)

        await send(sessions, uid, f"{first.month}/{first.day}に予約できますか？",
                   {"intent": "new", "date": first.isoformat()})
        assert (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual"

        # 本物の Gemini の読み取り（2026-12-14）：新しい日付を読めている
        await send(sessions, uid, f"じゃあ{second.month}/{second.day}は空いてますか？",
                   {"intent": "new", "date": second.isoformat(), "duration_minutes": 60})
        restated = await _state(sessions, uid)
        assert restated["mode"] == "autopilot_confirm_usual"
        assert restated["draft"]["date"] == second.isoformat()

        await tap(sessions, uid, USUAL_YES)
        after = await _state(sessions, uid)

    assert after["draft"]["date"] == second.isoformat(), "［はい］の後に、言い直す前の日に戻った"


@pytest.mark.asyncio
async def test_restating_the_date_is_not_counted_as_an_unclear_answer():
    """日付の言い直しは「分からない返事」ではない。2回言い直しても、やり直し・電話の案内にならない（I5）。"""
    async with clinic() as (sessions, ids):
        days = [_day(5), _day(6), _day(7)]
        uid, _patient_id, _menus = await _usual_patient(sessions, ids)
        await send(sessions, uid, f"{days[0].month}/{days[0].day}に予約したい", {"intent": "new", "date": days[0].isoformat()})
        for day in days[1:]:
            sent = await send(sessions, uid, f"やっぱり{day.month}/{day.day}で", {"intent": "new", "date": day.isoformat()})
            state = await _state(sessions, uid)
            assert state["mode"] == "autopilot_confirm_usual"
            assert "お電話" not in _text(sent) and "やり直" not in _text(sent)
        assert state["draft"]["date"] == days[2].isoformat()


# ─── 本人が言った施術時間・担当を いつもの で上書きしない ───


@pytest.mark.asyncio
async def test_a_short_duration_is_booked_as_20_minutes_not_the_usual_60():
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, _menus = await _usual_patient(sessions, ids)

        # 本物の Gemini の読み取り（2026-12-14）：10分と読めている
        asked = await send(sessions, uid, f"{day.month}/{day.day}の11時から10分だけお願いします",
                           {"intent": "new", "date": day.isoformat(), "time": "11:00", "duration_minutes": 10})
        assert (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual"
        assert "20分" in _text(asked) and "60分" not in _text(asked), _text(asked)

        await tap(sessions, uid, USUAL_YES)
        after = await _state(sessions, uid)

    assert after["draft"]["duration_minutes"] == 20


@pytest.mark.asyncio
async def test_a_named_practitioner_is_kept_through_the_usual_confirm():
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, _menus = await _usual_patient(sessions, ids)

        asked = await send(sessions, uid, f"{day.month}/{day.day}の11時から上田先生でお願いします",
                           {"intent": "new", "date": day.isoformat(), "time": "11:00", "practitioner": UEDA})
        if (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual":
            assert UEDA in _text(asked) or "上田" in _text(asked), _text(asked)
            await tap(sessions, uid, USUAL_YES)
        after = await _state(sessions, uid)

    assert after["draft"]["practitioner_id"] == ids["ueda"]


@pytest.mark.asyncio
async def test_the_usual_minutes_are_used_when_the_patient_said_nothing():
    """言っていなければ、いつもの の60分のまま（直しで いつもの が効かなくなっていないこと）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, _menus = await _usual_patient(sessions, ids)
        asked = await send(sessions, uid, f"{day.month}/{day.day}の11時から予約したいです",
                           {"intent": "new", "date": day.isoformat(), "time": "11:00"})
        assert "60分" in _text(asked)
        await tap(sessions, uid, USUAL_YES)
        after = await _state(sessions, uid)

    assert after["draft"]["duration_minutes"] == 60
    assert after["draft"]["practitioner_id"] == ids["tokita"]


# ─── 「施術時間を30分にしてほしい」は変更 ───


@pytest.mark.asyncio
async def test_a_duration_request_is_a_change_even_when_the_ai_reads_a_new_booking():
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])

        # 本物の Gemini の読み取り（2026-12-14）：intent が new になる
        sent = await send(sessions, uid, "施術時間を30分にしてほしいです",
                          {"intent": "new", "duration_minutes": 30, "missing_fields": ["date", "time"]})
        # 「予約」「変更」と言わない分数だけの文は、先に新しい予約か変更かを聞く（正解 Q21・IN15・A59。オーナーの判断 2026-12-16）
        assert (await _state(sessions, uid))["mode"] == "autopilot_entry_choice", _text(sent)
        sent = await tap(sessions, uid, "action=entry&choice=change")
        state = await _state(sessions, uid)
        assert state["mode"] == "autopilot_change_confirm", f"変更の確認へ進んでいない（{state['mode']}）: {_text(sent)}"
        assert "11:00" in _text(sent) and "11:30" in _text(sent), _text(sent)

        await tap(sessions, uid, "action=confirm&form=change&answer=yes")
        changed = await _get(sessions, own)

    assert changed.start_time == _at(day, "11:00")
    assert changed.end_time == _at(day, "11:30")


@pytest.mark.asyncio
async def test_a_duration_request_without_any_reservation_is_not_treated_as_a_change():
    """予約が無い人の「30分にしてほしい」は、今までどおり新しい予約の話（変更の流れ・人への引き継ぎに入らない）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _usual_patient(sessions, ids)
        sent = await send(sessions, uid, "30分にしてほしいです", {"intent": "new", "duration_minutes": 30})
        state = await _state(sessions, uid)
        reservations = await _reservations(sessions, patient_id)

    assert state["mode"] not in {"autopilot_change_confirm", "manual"}, _text(sent)
    assert reservations == []


@pytest.mark.asyncio
async def test_a_new_booking_with_a_date_and_minutes_is_not_a_duration_change():
    """予約がある人でも、日時の入った「◯日の10時から30分にしてほしい」は施術時間だけの変更ではない。"""
    async with clinic() as (sessions, ids):
        day, other = _day(), _day(8)
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])
        await send(sessions, uid, f"{other.month}/{other.day}の10時から30分にしてほしいです",
                   {"intent": "new", "date": other.isoformat(), "time": "10:00", "duration_minutes": 30})
        kept = await _get(sessions, own)

    assert kept.end_time == _at(day, "12:00")


# ─── 遅刻の連絡（正解 I4） ───
# 本物の Gemini は「10分ほど遅れそうです」「少し遅れそうです」を予約の変更（intent=change・人の対応は不要）と読む。
# そのため、施術時間を20分に縮める確認や、変える所のボタンが返っていた。

_LATE_READ_AS_CHANGE = {"intent": "change", "needs_human": False, "has_reservation_intent": True,
                        "duration_minutes": 10, "constraints": ["delay:10min"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["すみません、10分ほど遅れそうです", "すみません、少し遅れそうです", "5分遅刻します"])
async def test_a_late_notice_gets_the_late_notice_reply_even_when_the_ai_reads_a_change(text):
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])

        sent = await send(sessions, uid, text, _LATE_READ_AS_CHANGE)
        state = await _state(sessions, uid)
        reply = _text(sent)
        assert "ありがとうございます" in reply, reply
        assert "施術時間が短くなる" in reply, reply
        assert "このチャット" in reply, reply
        assert "よろしいですか" not in reply, reply
        assert state["mode"] == "autopilot_change_datetime"

        # 日時を言わない返事は、聞き返さずに終える
        ack = await send(sessions, uid, "了解です", {"intent": "other", "polarity": "affirmative",
                                                    "has_reservation_intent": False, "reply_action": "no_reply"})
        after = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert "?" not in _text(ack) and "？" not in _text(ack), _text(ack)
    assert after["mode"] in {None, "idle"}
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


@pytest.mark.asyncio
async def test_shifting_by_30_minutes_is_still_a_change_not_a_late_notice():
    """「30分遅らせたい」は開始をずらす変更（正解 F9）。遅刻の連絡にしない。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])
        sent = await send(sessions, uid, "30分遅らせたいです", {"intent": "change"})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert "11:30" in _text(sent) and "12:30" in _text(sent), _text(sent)
