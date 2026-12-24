"""変更の流れ（正解 F13・CD53〜CD55）と、止めている時間（正解 D15）を、本物の PostgreSQL で固定する。

オーナーの判断（2026-12-19）：
- F13：変更の途中で、変更先が取れないと伝えたあとに「30分でもだめですか？」のように施術時間を短くしたいと言われたら、
  取れなかった変更先の時刻を起点に、その施術時間が収まる枠を探し、日時と施術時間をまとめて変える確認を出す
  （新しい予約の D17 と同じ）。変更先が今日なら D18 と同じく今日のうちで探し、明日以降を勝手に案内しない。
- D15：施術者の予約を止めている時間（枠オサエ・時間休・休暇など、1日まるごとでも時間帯だけでも）には、LINE で予約を
  入れない・変更で動かさない・空いていると案内しない。案内したあとに止められても、「はい」の時点で止まっていれば入れない。

Claude Code が決めたこと：CD53（変更で今日に動かすときは先生を変えない・明日以降を勝手に出さない・「やっぱり明日」は
D19 と同じ）／CD54（F13 を当てる範囲＝変更先が取れなかったと伝えたあと・その近くの枠を出したあと。「もっと早く」から
出した候補のあとは今の予約の施術時間の話のまま）／CD55（変更の確認に元の日時も書く）。

見るのは返信の文面と、予約ボード（reservations）と会話の状態。AI の読み取りは「正しく読めた」ときの値に固定する
（Gemini は呼ばない）。「いま」は 2026-12-22(火) 10:15 に固定する。
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi import HTTPException

from app.models.practitioner_schedule import ScheduleOverride
from app.services import line_composer
from app.services.reservation_service import reschedule_reservation
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import _at, _buttons, _patient, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_shorten_real_db import _block, _stop
from tests.test_line_same_day_lead_real_db import (
    TODAY,
    _now,
    _press_at,
    _say_at,
    _set_state_at,
    _state,
)
from tests.test_line_time_date_real_db import _received_at

TOMORROW = TODAY + timedelta(days=1)
_APOLOGY = "本日はご変更をお取りできず申し訳ございません"
_REASONS = ("枠オサエ", "時間休", "休暇", "不在")


def _change(day: date | None = None, time_text: str | None = None, **extra) -> dict:
    parse = {"intent": "change", "has_reservation_intent": True, **extra}
    if day:
        parse["date"] = day.isoformat()
    if time_text:
        parse["time"] = time_text
    return parse


_PLAIN = {"intent": "change", "has_reservation_intent": True}


async def _ready(sessions, ids, *, day: date = TOMORROW, start: str = "10:00", minutes: int = 60):
    """今の予約（時田・マッスルセラピー）を1件持つ人が、変更の話の途中にいる。"""
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    own = await _reserve(
        sessions, patient_id, ids["tokita"], day, start, minutes, menus["muscle"], menus["self_pay_color"]
    )
    await _set_state_at(
        sessions, uid, _now(10, 14), "autopilot_change_datetime", {"autopilot_change_reservation_id": own}
    )
    return uid, patient_id, own, menus


async def _ask_today_3pm(sessions, uid, *, moment=None):
    return await _say_at(sessions, uid, moment or _now(10, 15), "今日の15時に変更したいです", _change(TODAY, "15:00"))


def _candidates(state: dict) -> list[dict]:
    return (state["draft"].get("autopilot_offer") or {}).get("candidates") or []


def _no_tomorrow(text: str) -> bool:
    return "明日" not in text and "12/23" not in text and "12月23日" not in text


def _span(reservation) -> tuple[str, str]:
    return (
        reservation.start_time.astimezone(JST).strftime("%m-%d %H:%M"),
        reservation.end_time.astimezone(JST).strftime("%H:%M"),
    )


# ─── F13：変更先が取れなかったあとの「30分でもだめですか？」 ───


@pytest.mark.asyncio
async def test_f13_thirty_minutes_after_the_change_target_was_refused_confirms_date_and_length_together_today():
    """明日10:00の予約を「今日の15時に」→ 時田15:00は埋まり、上田15:00が出る。「30分でもだめですか？」→ 取れなかった
    今日15:00を起点に、時田で30分が入る 16:10 の確認（日時と施術時間をまとめて・元の日時も）。予約は「はい」まで動かない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "16:10")
        await _block(sessions, ids["tokita"], TODAY, "16:40", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "15:00")
        await _block(sessions, ids["ueda"], TODAY, "17:00", "21:00")
        await _ask_today_3pm(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", _PLAIN)
        state = await _state(sessions, uid)
        unmoved = await _get(sessions, own)

    text = _text(sent)
    draft = state["draft"]
    assert state["mode"] == "autopilot_change_confirm", text
    assert draft["autopilot_change_start_time_iso"].startswith(f"{TODAY.isoformat()}T16:10"), draft
    assert draft["autopilot_change_end_time_iso"].startswith(f"{TODAY.isoformat()}T16:40"), draft
    assert draft["autopilot_change_practitioner_id"] == ids["tokita"], "変更で担当を勝手に変えない（F2・CD53）"
    assert "16:10" in text and "30分" in text, text
    assert "12/23" in text and "10:00" in text, f"元の日時も書く（CD55）: {text}"
    assert _span(unmoved) == ("12-23 10:00", "11:00"), "確認の「はい」の前に予約は動かさない"


@pytest.mark.asyncio
async def test_f13_yes_moves_the_reservation_to_that_start_with_that_length():
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "16:10")
        await _block(sessions, ids["tokita"], TODAY, "16:40", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "15:00")
        await _block(sessions, ids["ueda"], TODAY, "17:00", "21:00")
        await _ask_today_3pm(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", _PLAIN)
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        moved = await _get(sessions, own)

    assert _span(moved) == (f"{TODAY:%m-%d} 16:10", "16:40")
    assert moved.practitioner_id == ids["tokita"]


@pytest.mark.asyncio
async def test_f13_never_offers_tomorrow_or_another_practitioner_when_nothing_fits_today():
    """時田は今日ずっと埋まり、上田は 15:00〜16:00 が空き：最初の返事は今までどおり（上田15:00）。「30分でも」→ 変更の担当は
    時田のまま・今日に入る枠が無い：おわびして何日かを聞く。明日以降の枠も、上田への変更も出さない（CD53）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "15:00")
        await _block(sessions, ids["ueda"], TODAY, "16:00", "21:00")
        first, _ = await _ask_today_3pm(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", _PLAIN)
        state = await _state(sessions, uid)
        unmoved = await _get(sessions, own)

    text = _text(sent)
    assert state["mode"] == "autopilot_change_datetime", text
    assert "何日" in text and "本日" in text, text
    assert _no_tomorrow(text) and "上田" not in text, text
    assert _candidates(state) == [] or all(c["date"] == TODAY.isoformat() for c in _candidates(state))
    assert _span(unmoved) == ("12-23 10:00", "11:00")
    assert "15:00" in _text(first)


@pytest.mark.asyncio
async def test_f13_short_wording_without_minutes_offers_the_longest_that_fits_from_the_refused_time():
    """分数を言わない「短い時間でもいいのでできませんか？」：取れなかった15:00を起点に、時田で入る最長（16:10〜30分）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "16:10")
        await _block(sessions, ids["tokita"], TODAY, "16:40", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "15:00")
        await _block(sessions, ids["ueda"], TODAY, "17:00", "21:00")
        await _ask_today_3pm(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "短い時間でもいいのでできませんか？", _PLAIN)
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "autopilot_change_confirm", text
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{TODAY.isoformat()}T16:10")
    assert state["draft"]["autopilot_change_end_time_iso"].startswith(f"{TODAY.isoformat()}T16:40")
    assert "30分" in text and _no_tomorrow(text.replace("12/23(水) 10:00", "")), text


@pytest.mark.asyncio
async def test_f13_the_first_fit_from_the_refused_time_is_confirmed_not_an_earlier_or_later_one():
    """時田は 15:30〜16:00 と 17:00〜17:30 が空き：30分が収まる、起点以降で最初の枠（15:30）の確認。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "15:30")
        await _block(sessions, ids["tokita"], TODAY, "16:00", "17:00")
        await _block(sessions, ids["tokita"], TODAY, "17:30", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "15:00")
        await _block(sessions, ids["ueda"], TODAY, "17:00", "21:00")
        await _ask_today_3pm(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", _PLAIN)
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{TODAY.isoformat()}T15:30")


@pytest.mark.asyncio
async def test_f13_short_and_full_length_slots_of_the_same_practitioner_are_offered_with_their_minutes():
    """分数を言わない「短くてもいい」：時田は 15:30〜16:00（30分）と 17:00〜18:00（60分）が空き。短縮（15:30〜30分）と
    後ろの枠（17:00〜60分）を、どちらも打ち消さずにボタンで案内する（D18 の同じ担当の2つ）。選ぶと日時と施術時間をまとめた確認。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "15:30")
        await _block(sessions, ids["tokita"], TODAY, "16:00", "17:00")
        await _block(sessions, ids["tokita"], TODAY, "18:00", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        await _say_at(sessions, uid, _now(10, 15), "今日の15時に変更したいです", _change(TODAY, "15:00"))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "短い時間でもいいのでできませんか？", _PLAIN)
        offered = await _state(sessions, uid)
        labels = [button.get("label") or "" for button in _buttons(sent)]
        pick = next(label for label in labels if "15:30" in label)
        confirm, _ = await _press_at(sessions, uid, _now(10, 17), sent, pick)
        state = await _state(sessions, uid)

    found = [(c["start"], c["duration_minutes"]) for c in _candidates(offered)]
    assert found == [("15:30", 30), ("17:00", 60)], found
    assert _no_tomorrow(_text(sent).replace("12/23(水) 10:00", ""))
    assert state["mode"] == "autopilot_change_confirm", _text(confirm)
    assert state["draft"]["autopilot_change_end_time_iso"].startswith(f"{TODAY.isoformat()}T16:00")


@pytest.mark.asyncio
async def test_f13_applies_also_when_the_target_day_is_not_today():
    """明日以降が変更先のときも、取れなかった変更先の時刻を起点に、その日の中で探す（今日へ飛ばない）。"""
    day = TODAY + timedelta(days=2)
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, day=TODAY + timedelta(days=3))
        await _block(sessions, ids["tokita"], day, "09:00", "17:00")
        await _block(sessions, ids["tokita"], day, "17:30", "21:00")
        await _block(sessions, ids["ueda"], day, "09:00", "21:00")
        await _say_at(sessions, uid, _now(10, 15), "明後日の15時に変更したいです", _change(day, "15:00"))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", _PLAIN)
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{day.isoformat()}T17:00")
    assert state["draft"]["autopilot_change_end_time_iso"].startswith(f"{day.isoformat()}T17:30")


@pytest.mark.asyncio
async def test_f13_keeps_f6_when_nothing_was_refused():
    """変更先が取れなかった話が無いときの「30分にしてください」は今までどおり、今の予約の開始のまま施術時間だけ変える（F6）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分にしてください", {**_PLAIN, "duration_minutes": 30})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{TOMORROW.isoformat()}T10:00")
    assert state["draft"]["autopilot_change_end_time_iso"].startswith(f"{TOMORROW.isoformat()}T10:30")


@pytest.mark.asyncio
async def test_f13_does_not_apply_to_candidates_made_from_earlier_or_later():
    """「もっと早い時間に」から出た候補のあとの「30分でも」は、これまでどおり今の予約の施術時間の話（CD54・F6）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, start="14:00")
        await _say_at(
            sessions, uid, _now(10, 15), "もっと早い時間にしたいです", {**_PLAIN, "constraints": ["earlier"]}
        )
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", {**_PLAIN, "duration_minutes": 30})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{TOMORROW.isoformat()}T14:00")
    assert state["draft"]["autopilot_change_end_time_iso"].startswith(f"{TOMORROW.isoformat()}T14:30")


# ─── CD53：やっぱり明日 ───


@pytest.mark.asyncio
async def test_cd53_changing_to_tomorrow_after_today_was_refused_apologizes_and_asks_the_time():
    """今日の変更先が取れなかったあとの「やっぱり明日にしてください」：おわびして「明日は何時から」。候補は勝手に出さない。
    変更の話のまま（新しい予約として扱わない）。続けて時刻を言えばその日の確認（施術時間は今の予約のまま・CD49）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, own, _menus = await _ready(sessions, ids, day=TODAY + timedelta(days=2))
        await _block(sessions, ids["tokita"], TODAY, "09:00", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "15:00")
        await _block(sessions, ids["ueda"], TODAY, "16:00", "21:00")
        await _ask_today_3pm(sessions, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "やっぱり明日にしてください", _change(TOMORROW)
        )
        state = await _state(sessions, uid)
        after, _ = await _say_at(
            sessions, uid, _now(10, 17), "14時でお願いします", {**_PLAIN, "time": "14:00"}
        )
        confirm_state = await _state(sessions, uid)

    text = _text(sent)
    assert _APOLOGY in text and "明日は何時" in text, text
    assert state["mode"] == "autopilot_change_datetime", state["mode"]
    assert _candidates(state) == [], "候補は勝手に出さない"
    assert state["draft"]["autopilot_change_reservation_id"] == own
    assert confirm_state["mode"] == "autopilot_change_confirm", _text(after)
    draft = confirm_state["draft"]
    assert draft["autopilot_change_start_time_iso"].startswith(f"{TOMORROW.isoformat()}T14:00"), draft
    assert draft["autopilot_change_end_time_iso"].startswith(f"{TOMORROW.isoformat()}T15:00"), "施術時間は今の予約のまま"
    assert _APOLOGY not in _text(after), "おわびは1回"


@pytest.mark.asyncio
async def test_cd53_date_and_time_together_apologizes_once_and_confirms():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids, day=TODAY + timedelta(days=2))
        await _block(sessions, ids["tokita"], TODAY, "09:00", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "15:00")
        await _block(sessions, ids["ueda"], TODAY, "16:00", "21:00")
        await _ask_today_3pm(sessions, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "やっぱり明日の14時にしてください", _change(TOMORROW, "14:00")
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _APOLOGY in text, text
    assert state["mode"] == "autopilot_change_confirm", text
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{TOMORROW.isoformat()}T14:00")


@pytest.mark.asyncio
async def test_cd53_no_apology_when_today_was_not_refused():
    """今日の変更先が取れていた（確認が出ている）あとの別の日は、おわびなしのふだんの言い直し。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids, day=TODAY + timedelta(days=2))
        await _say_at(sessions, uid, _now(10, 15), "今日の15時に変更したいです", _change(TODAY, "15:00"))
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm"
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "やっぱり明日の14時にしてください", _change(TOMORROW, "14:00"))

    assert _APOLOGY not in _text(sent)


# ─── CD55：変更の確認に元の日時も書く ───


@pytest.mark.asyncio
async def test_cd55_every_change_confirmation_also_says_the_original_date_and_time():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の14時に変更したいです", _change(TOMORROW, "14:00")
        )

    text = _text(sent)
    assert "12/23(水) 10:00〜11:00" in text, text
    assert "12/23(水) 14:00〜15:00" in text, text


# ─── D15：止めている時間 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["枠オサエ", "時間休", "休暇"])
async def test_d15_yes_after_the_target_was_stopped_does_not_move_the_reservation(reason):
    """明日14:00への変更を確認したあと、時田のその時間が止められた（理由は何でも同じ）。「はい」でも動かさない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の14時に変更したいです", _change(TOMORROW, "14:00")
        )
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm"
        await _stop(sessions, ids["tokita"], TOMORROW, "14:30", "15:30", reason)
        done, _ = await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        unmoved = await _get(sessions, own)

    assert _span(unmoved) == ("12-23 10:00", "11:00")
    assert not any(word in _text(done) for word in _REASONS), "止めている理由は患者向けの文に書かない"


@pytest.mark.asyncio
async def test_d15_yes_after_the_whole_day_was_stopped_does_not_move_the_reservation():
    """1日まるごとの休み（臨時休み）になっていた：動かさない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, day=TODAY + timedelta(days=2))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の14時に変更したいです", _change(TOMORROW, "14:00")
        )
        async with sessions() as db:
            db.add(ScheduleOverride(practitioner_id=ids["tokita"], date=TOMORROW, is_working=False, reason="休暇"))
            await db.commit()
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        unmoved = await _get(sessions, own)

    assert _span(unmoved)[0] == f"{TODAY + timedelta(days=2):%m-%d} 10:00"


@pytest.mark.asyncio
async def test_d15_a_stopped_time_is_not_offered_as_a_change_candidate():
    """時田の今日15:00〜16:00が止められている：「今日の15時に」の候補に時田15:00を出さない・理由を書かない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids)
        await _stop(sessions, ids["tokita"], TODAY, "15:00", "16:00", "枠オサエ")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        sent, _ = await _ask_today_3pm(sessions, uid)
        state = await _state(sessions, uid)

    assert state["mode"] != "autopilot_change_confirm", _text(sent)
    assert all(
        not (c["practitioner_id"] == ids["tokita"] and "15:00" <= c["start"] < "16:00") for c in _candidates(state)
    ), _candidates(state)
    assert not any(word in _text(sent) for word in _REASONS), _text(sent)


@pytest.mark.asyncio
async def test_d15_a_stopped_time_is_not_used_by_the_shortened_change_offer():
    """F13 の短縮の案内も、止めている時間には入れない：時田は 16:10〜16:40 が空きだが 16:20 から止めている → 10分だけ → 出さない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "16:10")
        await _block(sessions, ids["tokita"], TODAY, "16:40", "21:00")
        await _stop(sessions, ids["tokita"], TODAY, "16:20", "16:40", "時間休")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "15:00")
        await _block(sessions, ids["ueda"], TODAY, "16:00", "21:00")
        await _ask_today_3pm(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", _PLAIN)
        state = await _state(sessions, uid)
        unmoved = await _get(sessions, own)

    assert state["mode"] != "autopilot_change_confirm", _text(sent)
    assert "16:10" not in _text(sent)
    assert _span(unmoved) == ("12-23 10:00", "11:00")


@pytest.mark.asyncio
async def test_d15_new_booking_yes_after_the_slot_was_stopped_does_not_book():
    """新しい予約も同じ：案内したあとに止められても、「はい」の時点で止まっていれば入れない。"""
    from tests.test_line_menu_real_db import _reservations
    from tests.test_line_same_day_lead_real_db import _start

    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "今日の16時でお願いします",
            {"intent": "new", "date": TODAY.isoformat(), "time": "16:00", "duration_minutes": 60,
             "menu_name": "マッスルセラピー", "practitioner": "時田"},
        )
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm"
        await _stop(sessions, ids["tokita"], TODAY, "16:00", "17:00", "枠オサエ")
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        rows = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == TODAY]

    assert rows == []


@pytest.mark.asyncio
async def test_d15_rescheduling_with_the_line_rule_refuses_stopped_times_but_the_staff_board_still_can():
    """予約の動かし方の部品：LINE の変更（enforce_practitioner_stops=True）は止めている時間に動かさない。
    スタッフの予約表（既定）は今までどおりスタッフの判断で動かせる。"""
    async with clinic() as (sessions, ids):
        _uid, _patient_id, own, _menus = await _ready(sessions, ids)
        await _stop(sessions, ids["tokita"], TOMORROW, "14:00", "15:00", "枠オサエ")
        async with sessions() as db:
            with pytest.raises(HTTPException) as error:
                await reschedule_reservation(
                    db, own, _at(TOMORROW, "14:00"), _at(TOMORROW, "15:00"), ids["tokita"],
                    enforce_practitioner_stops=True,
                )
        assert error.value.status_code == 400
        assert _span(await _get(sessions, own))[0] == f"{TOMORROW:%m-%d} 10:00"
        async with sessions() as db:
            await reschedule_reservation(db, own, _at(TOMORROW, "14:00"), _at(TOMORROW, "15:00"), ids["tokita"])
        assert _span(await _get(sessions, own))[0] == f"{TOMORROW:%m-%d} 14:00"


# ─── D15：返事の見張りは、止めている時刻を「空いている」の根拠にしない ───


def test_d15_a_stopped_time_is_not_a_fact_that_allows_saying_it_is_free():
    context = {
        "clinic": {
            "practitioners": [
                {"name": "時田", "off_days": [], "unavailable_times": ["12/22(火) 15:00〜16:00(枠オサエ)"]}
            ]
        },
        "patient_message": "今日は空いていますか？",
    }
    assert line_composer._has_temporal_contradiction(context, "本日15:00から空いております。", "question")
    # 止めている日付そのものは事実として言える
    assert not line_composer._has_temporal_contradiction(context, "12/22(火)はご案内できるお時間がございます。", "question")
    # 空いている枠としてコードが渡した時刻は言える
    with_candidate = {**context, "alternatives": [{"date": "2026-12-22", "start": "16:00", "end": "17:00"}]}
    assert not line_composer._has_temporal_contradiction(with_candidate, "16:00からご案内できます。", "question")
    assert line_composer._has_temporal_contradiction(with_candidate, "15:00からご案内できます。", "question")


def test_d15_stop_times_in_a_nested_unavailable_times_box_are_also_not_facts():
    context = {"schedule": {"unavailable_times": [{"start_time": "13:00", "end_time": "14:00", "reason": "時間休"}]}}
    times, _dates = line_composer._temporal_facts(context, strict=False)
    assert (13, 0) not in times and (14, 0) not in times


# ─── 点検で足したもの：戻したら落ちるように、境目と持ち越しを固定する ───


@pytest.mark.asyncio
async def test_f13_counts_the_reservation_being_moved_as_free_when_it_is_today():
    """今日17:00の予約を持つ人が「今日の15時に」→ 取れず → 「45分でもだめですか？」。時田は 16:30〜17:00 が空きで、
    17:00〜18:00 は動かそうとしている予約自身。自分の枠を空きに数えれば 16:30 から45分が入る（数えないと入らない）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, day=TODAY, start="17:00")
        await _block(sessions, ids["tokita"], TODAY, "09:00", "16:30")
        await _block(sessions, ids["tokita"], TODAY, "18:00", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        await _ask_today_3pm(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "45分でもだめですか？", _PLAIN)
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{TODAY.isoformat()}T16:30")
    assert state["draft"]["autopilot_change_end_time_iso"].startswith(f"{TODAY.isoformat()}T17:15")


@pytest.mark.asyncio
async def test_f13_counts_the_reservation_being_moved_as_free_when_the_day_is_not_today():
    day = TODAY + timedelta(days=2)
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids, day=day, start="17:00")
        await _block(sessions, ids["tokita"], day, "09:00", "16:30")
        await _block(sessions, ids["tokita"], day, "18:00", "21:00")
        await _block(sessions, ids["ueda"], day, "09:00", "21:00")
        await _say_at(sessions, uid, _now(10, 15), "明後日の15時に変更したいです", _change(day, "15:00"))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "45分でもだめですか？", _PLAIN)
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{day.isoformat()}T16:30")
    assert state["draft"]["autopilot_change_end_time_iso"].startswith(f"{day.isoformat()}T17:15")


@pytest.mark.asyncio
async def test_cd53_nothing_left_today_says_so_and_then_tomorrow_is_asked_after_an_apology():
    """今日は2人とも終日埋まり：「直前に埋まりました」ではなく、案内できる枠が無いと伝えて何日かを聞く（明日以降は出さない）。
    続けて「やっぱり明日」→ 何時からか（取れなかった今日の話が残っている）。直前の返事でおわびしたので重ねない（CD50）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, day=TODAY + timedelta(days=2))
        await _block(sessions, ids["tokita"], TODAY, "09:00", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        first, _ = await _ask_today_3pm(sessions, uid)
        after_first = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "やっぱり明日にしてください", _change(TOMORROW))
        state = await _state(sessions, uid)

    text = _text(first)
    assert "ご案内できる枠がございません" in text and "何日" in text, text
    assert "直前" not in text and _no_tomorrow(text), text
    assert after_first["mode"] == "autopilot_change_datetime"
    assert "申し訳" in text and "申し訳" not in _text(sent) and "明日は何時" in _text(sent), _text(sent)
    assert state["draft"]["autopilot_change_reservation_id"] == own


@pytest.mark.asyncio
async def test_f13_is_not_kept_after_candidates_were_made_from_earlier_even_if_a_target_was_refused_before():
    """今日15:00が取れず（起点が残る）→「もっと早い時間に」で候補が出る → 「30分でも」は、起点ではなく今の予約の施術時間の話（F6）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids, start="14:00")
        await _block(sessions, ids["tokita"], TODAY, "09:00", "21:00")
        # 「もっと早い時間」は見せた候補の日（今日）の中で先を探す（F12・E4・Q39）ので、今日の早い枠も空けておく
        await _block(sessions, ids["ueda"], TODAY, "16:00", "21:00")
        await _ask_today_3pm(sessions, uid)
        assert "autopilot_change_wanted" in (await _state(sessions, uid))["draft"]
        await _say_at(
            sessions, uid, _now(10, 16), "もっと早い時間にしたいです", {**_PLAIN, "constraints": ["earlier"]}
        )
        state = await _state(sessions, uid)
        assert "autopilot_change_wanted" not in state["draft"], state["draft"]
        sent, _ = await _say_at(sessions, uid, _now(10, 17), "30分でもだめですか？", {**_PLAIN, "duration_minutes": 30})
        confirmed = await _state(sessions, uid)

    assert confirmed["mode"] == "autopilot_change_confirm", _text(sent)
    assert confirmed["draft"]["autopilot_change_start_time_iso"].startswith(f"{TOMORROW.isoformat()}T14:00")
    assert confirmed["draft"]["autopilot_change_end_time_iso"].startswith(f"{TOMORROW.isoformat()}T14:30")


@pytest.mark.asyncio
async def test_f13_ignores_a_refused_target_left_over_from_a_past_day():
    """前の日から残った「取れなかった変更先」で、過去の日へ案内しない：今までどおり今の予約の施術時間の話（F6）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        own = await _reserve(
            sessions, patient_id, ids["tokita"], TOMORROW, "10:00", 60, menus["muscle"], menus["self_pay_color"]
        )
        stale = {
            "date": (TODAY - timedelta(days=1)).isoformat(),
            "time": "15:00",
            "practitioner_id": ids["tokita"],
            "practitioner_name": "時田",
            "minutes": 60,
        }
        await _set_state_at(
            sessions, uid, _now(10, 14), "autopilot_change_datetime",
            {"autopilot_change_reservation_id": own, "autopilot_change_wanted": stale},
        )
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", {**_PLAIN, "duration_minutes": 30})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{TOMORROW.isoformat()}T10:00")
    assert state["draft"]["autopilot_change_end_time_iso"].startswith(f"{TOMORROW.isoformat()}T10:30")
