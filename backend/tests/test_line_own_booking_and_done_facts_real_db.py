"""LINE自動予約：言われた時刻が患者さん自身の別の予約と重なるとき・完了の文の事実・止めている時間の言い方を、
本物の PostgreSQL で固定する。

決めごと：
- D9・CD25・CD29：空きがあるのに「埋まっている」と言わない。事実と違う「埋まりました」は使わない。D14：なぜ取れないかを候補の前に伝える。
- Claude Code が決めたこと（CD58・2026-12-23。根拠は D9・D14・Q14・Q20・CD29）：患者さん自身の別の予約と重なるときは、そのご予約の日時・担当を
  伝え、重ならない近い候補を出す。新しい予約の途中では、予約の変更という道も1行で添える（Q20＝「変更」という言葉があれば今の予約の変更に進む）。
  二重の予約は作らない（場面は、新しい予約・変更の動かし先・「はい」の時点）。
- Claude Code が決めたこと（2026-12-23。根拠は E6・D13・D8）：完了の文（確定・変更・取消）に、確認の文と同じ事実（月日・曜日・開始時刻・
  分数・担当）を1行で入れる。

「いま」は 2026-12-22(火) 10:15 に固定する。AI の読み取りは「正しく読めた」ときの値に固定する（Gemini は呼ばない）。
"""
from __future__ import annotations

from datetime import datetime, time

import pytest
from sqlalchemy import select

from app.models.reservation import Reservation
from app.services.line_composer import _fallback
from app.services.reply_plan import done_plan
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import ENTRY_CHOICES, _get, _reserve
from tests.test_line_change_cancel_real_db import _buttons, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import _now, _press_at, _say_at, _set_state_at, _state, _tap_at
from tests.test_line_shorten_real_db import TODAY, TOMORROW, _block, _booked, _new, _stop
from tests.test_line_today_options_real_db import _ask, _candidates, _day_busy, _no_tomorrow, _ready, _usual

# 自分の予約と重なる・スタッフが止めているだけのときに使ってはいけない言い方（正解 D9・CD25・CD29）
_SAYS_TAKEN = ("満席", "いっぱい", "埋まって", "埋まり", "空きがございません", "空きがなくなり", "空いておりません")
# 止めている理由は患者向けの文に書かない（正解 D15・CD22）
_REASONS = ("枠オサエ", "時間休", "休暇", "不在", "休み")
_OWN = "ご自身のご予約"
_HOW_TO_CHANGE = "予約を変更したい"


def _labels(sent: list[dict]) -> list[str]:
    return [item["label"] for item in _buttons(sent)]


def _minutes_of(hhmm: str) -> int:
    hour, minute = str(hhmm)[:5].split(":")
    return int(hour) * 60 + int(minute)


def _overlapping(candidates: list[dict], day, start: str, end: str) -> list[tuple[str, str]]:
    """候補のうち、その日の start〜end と重なるもの。"""
    return [
        (c["start"], c["end"])
        for c in candidates
        if str(c["date"]) == day.isoformat()
        and _minutes_of(c["start"]) < _minutes_of(end)
        and _minutes_of(c["end"]) > _minutes_of(start)
    ]


def _start_label(reservation: Reservation) -> str:
    return f"{reservation.start_time.astimezone(JST):%m/%d %H:%M}"


async def _set_status(sessions, reservation_id: int, status: str) -> None:
    async with sessions() as db:
        row = (await db.execute(select(Reservation).where(Reservation.id == reservation_id))).scalar_one()
        row.status = status
        await db.commit()


# ─── 新しい予約：言われた時刻が、ご自身の別の予約と重なる ───
# 日時だけの文は、予約がある人には新しい予約か変更かを先に聞く（正解 Q19・Q21）。ここは新しい予約の話なので「予約」と言う


@pytest.mark.asyncio
async def test_new_booking_over_own_reservation_tells_that_reservation_and_offers_slots_beside_it():
    """上田の明日 15:00〜16:00 に予約がある人が「明日の15時から60分」（いつもの担当は時田・時田は空いている）。
    「空きがございません」ではなくご自身のご予約を伝え、重ならない候補を出す。予約は増えない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の15時から60分で予約をお願いします",
            _usual("15:00", date=TOMORROW.isoformat()),
        )
        state = await _state(sessions, uid)
        booked = _booked(await _reservations(sessions, patient_id), TOMORROW)

    text = _text(sent)
    assert _OWN in text and "12/23(水) 15:00〜16:00" in text and "上田" in text, text
    assert _HOW_TO_CHANGE in text, "今の予約の変更という道も選べる（Claude Code が決めたこと）"
    assert not any(word in text for word in _SAYS_TAKEN), text
    found = _candidates(state)
    assert state["mode"] == "adjusting" and found, text
    assert _overlapping(found, TOMORROW, "15:00", "16:00") == [], found
    assert booked == ["15:00-16:00"], "聞いただけで予約は増えない"


@pytest.mark.asyncio
async def test_the_candidate_beside_own_reservation_can_be_picked_and_booked():
    """重ならない候補は、押して「はい」でそのまま予約になる（二重の予約にはならない）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の15時から60分で予約をお願いします",
            _usual("15:00", date=TOMORROW.isoformat()),
        )
        first = _candidates(await _state(sessions, uid))[0]
        sent = await _tap_at(sessions, uid, _now(10, 16), _buttons(sent)[0]["data"])
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        booked = _booked(await _reservations(sessions, patient_id), TOMORROW)

    assert booked == sorted(["15:00-16:00", f"{first['start']}-{first['end']}"]), booked


@pytest.mark.asyncio
async def test_new_booking_with_a_named_practitioner_over_own_reservation_with_the_same_practitioner():
    """時田を指名・時田に自分の 15:00 の予約がある。時田の枠を塞いでいるのは自分の予約なので「時田の空きがございません」とは言わない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "15:00", 60, menus["muscle"])
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の15時30分から時田先生で60分、予約をお願いします", _new("15:30", day=TOMORROW)
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _OWN in text and "12/23(水) 15:00〜16:00" in text, text
    assert not any(word in text for word in _SAYS_TAKEN), text
    assert _overlapping(_candidates(state), TOMORROW, "15:00", "16:00") == []


@pytest.mark.asyncio
async def test_new_booking_over_own_reservation_when_nothing_else_is_free_that_day():
    """重ならない枠がその日に1つも無い（指名の時田は自分の予約の時間だけ空いている）。ご自身のご予約を伝え、別の日時を聞く。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        await _day_busy(sessions, ids["tokita"], ("15:00", "16:00"), day=TOMORROW)
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の15時から時田先生で60分、予約をお願いします", _new("15:00", day=TOMORROW)
        )
        state = await _state(sessions, uid)
        booked = _booked(await _reservations(sessions, patient_id), TOMORROW)

    text = _text(sent)
    assert _OWN in text and "12/23(水) 15:00〜16:00" in text, text
    assert not any(word in text for word in ("満席", "いっぱい", "埋まって", "埋まり", "空きがなくなり")), text
    assert _overlapping(_candidates(state), TOMORROW, "15:00", "16:00") == []
    assert booked == ["15:00-16:00"]


@pytest.mark.asyncio
async def test_today_over_own_reservation_offers_only_today_and_never_overlaps():
    """今日の 15:00 に自分の予約がある人が「今日の15時から60分」。今日のうちの重ならない形を案内し、明日以降は出さない（D18）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, patient_id, ids["ueda"], TODAY, "15:00", 60, menus["muscle"])
        sent = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分で予約をお願いします", _usual("15:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _OWN in text and "12/22(火) 15:00〜16:00" in text, text
    assert not any(word in text for word in _SAYS_TAKEN), text
    assert _no_tomorrow(text), text
    assert _candidates(state), text
    assert _overlapping(_candidates(state), TODAY, "15:00", "16:00") == [], _candidates(state)


@pytest.mark.asyncio
async def test_today_over_own_reservation_without_any_other_slot_asks_the_day():
    """今日は自分の予約の時間しか空いていない。ご自身のご予約を伝えたうえで、何日かを聞く（CD46）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, patient_id, ids["ueda"], TODAY, "15:00", 60, menus["muscle"])
        await _day_busy(sessions, ids["tokita"], ("15:00", "16:00"))
        await _block(sessions, ids["ueda"], TODAY, "09:00", "15:00")
        await _block(sessions, ids["ueda"], TODAY, "16:00", "21:00")
        sent = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分で予約をお願いします", _usual("15:00"))

    text = _text(sent)
    assert _OWN in text and "12/22(火) 15:00〜16:00" in text, text
    assert "何日" in text and _no_tomorrow(text), text
    assert not any(word in text for word in ("満席", "いっぱい", "埋まって", "埋まり", "空きがなくなり")), text


@pytest.mark.asyncio
async def test_a_time_asked_among_candidates_over_own_reservation():
    """候補を出している途中の「15時は？」も同じ（明日 15:00 に自分の予約がある）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        await _ask(
            sessions, uid, _now(10, 15), "明日の午後に予約をお願いします",
            _usual(None, date=TOMORROW.isoformat(), constraints=["window:12:00-18:00"]),
        )
        first = _candidates(await _state(sessions, uid))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "15時は空いてますか？", {"intent": "new", "time": "15:00"})
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _overlapping(first, TOMORROW, "15:00", "16:00") == [], first
    assert _OWN in text and "12/23(水) 15:00〜16:00" in text, text
    assert not any(word in text for word in _SAYS_TAKEN), text
    assert _overlapping(_candidates(state), TOMORROW, "15:00", "16:00") == []


@pytest.mark.asyncio
async def test_saying_change_after_the_own_reservation_notice_offers_the_two_ways():
    """案内のとおり「予約を変更したい」と送ると、［新しく予約する］［予約を変更する］で聞く（Q41・F11）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        await _ask(
            sessions, uid, _now(10, 15), "明日の15時から60分で予約をお願いします",
            _usual("15:00", date=TOMORROW.isoformat()),
        )
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "予約を変更したい", {"intent": "change", "has_reservation_intent": True}
        )
        kept = await _get(sessions, own)

    assert _labels(sent) == ENTRY_CHOICES, _text(sent)
    assert kept.status == "CONFIRMED" and _start_label(kept) == "12/23 15:00"


@pytest.mark.asyncio
async def test_a_busy_slot_that_is_not_ones_own_is_still_told_as_no_opening():
    """自分の予約が別の時間にあるだけのときは、今までどおり「15:00〜は空きがございません」（D14）。自分の予約の話はしない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "18:00", 60, menus["muscle"])
        await _block(sessions, ids["tokita"], TOMORROW, "15:00", "16:00")
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の15時から時田先生で60分、予約をお願いします", _new("15:00", day=TOMORROW)
        )

    text = _text(sent)
    assert "15:00" in text and "空きがございません" in text and _OWN not in text, text


# ─── 新しい予約の「はい」の時点で重なった ───


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["CONFIRMED", "PENDING"])
async def test_yes_after_another_route_made_an_overlapping_own_reservation(status):
    """確認のあと「はい」の前に、別の道（電話など）で同じ時間の自分の予約が入った。新しい予約は作らず、ご自身のご予約と
    重ならない候補を伝える。「空きがなくなりました」とは言わない（CD29）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の15時から時田先生で60分お願いします", _new("15:00", day=TOMORROW)
        )
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _text(sent)
        own = await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        await _set_status(sessions, own, status)
        sent, _ = await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        state = await _state(sessions, uid)
        booked = _booked(await _reservations(sessions, patient_id), TOMORROW)

    text = _text(sent)
    assert booked == ["15:00-16:00"], "二重の予約は作らない"
    assert _OWN in text and "12/23(水) 15:00〜16:00" in text and "上田" in text, text
    assert not any(word in text for word in _SAYS_TAKEN), text
    assert "お取りしておりません" in text, "「はい」と答えた予約が取れたかどうかを、はっきり伝える"
    assert _candidates(state) and _overlapping(_candidates(state), TOMORROW, "15:00", "16:00") == [], text


@pytest.mark.asyncio
async def test_yes_when_the_very_same_reservation_already_exists():
    """「はい」の前に、確認したのと同じ枠（日時・担当）を電話で承っていた。もう取れているので、別の枠は勧めず済んだ旨を伝える（Q35）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の15時から時田先生で60分お願いします", _new("15:00", day=TOMORROW)
        )
        await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "15:00", 60, menus["muscle"])
        sent, _ = await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        state = await _state(sessions, uid)
        booked = _booked(await _reservations(sessions, patient_id), TOMORROW)

    text = _text(sent)
    assert booked == ["15:00-16:00"], "二重の予約は作らない"
    assert "すでに承っております" in text and "12/23(水) 15:00〜16:00" in text and "見本 時田" in text, text
    assert not _candidates(state) and not _buttons(sent), text


@pytest.mark.asyncio
async def test_yes_on_a_picked_candidate_after_an_overlapping_own_reservation_was_made():
    """候補を押したあとの確認の「はい」でも同じ。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の午後お願いします",
            _usual(None, date=TOMORROW.isoformat(), constraints=["window:12:00-18:00"]),
        )
        first = _candidates(await _state(sessions, uid))[0]
        sent = await _tap_at(sessions, uid, _now(10, 16), _buttons(sent)[0]["data"])
        assert (await _state(sessions, uid))["mode"] == "autopilot_slot_confirm", _text(sent)
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, first["start"], 60, menus["muscle"])
        sent, _ = await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert len(_booked(rows, TOMORROW)) == 1, "二重の予約は作らない"
    assert _OWN in text and f"12/23(水) {first['start']}" in text, text
    assert not any(word in text for word in _SAYS_TAKEN), text
    assert _overlapping(_candidates(state), TOMORROW, first["start"], first["end"]) == []


# ─── 変更：動かし先が、ご自身の別の予約と重なる ───


async def _two_own_reservations(sessions, ids):
    """動かす予約（時田・明日 13:00〜14:00）と、別の自分の予約（上田・明日 15:00〜16:00）。"""
    uid, patient_id, menus = await _ready(sessions, ids)
    moving = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "13:00", 60, menus["muscle"])
    other = await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
    return uid, patient_id, moving, other


async def _ask_change(sessions, uid, moving, time_text: str, said: str, day=TOMORROW):
    await _set_state_at(
        sessions, uid, _now(10, 15), "autopilot_change_datetime", {"autopilot_change_reservation_id": moving}
    )
    sent, _ = await _say_at(
        sessions, uid, _now(10, 15), said, {"intent": "change", "date": day.isoformat(), "time": time_text}
    )
    return sent


@pytest.mark.asyncio
async def test_moving_a_reservation_onto_another_own_reservation_is_told_and_beside_slots_are_offered():
    """13:00 の予約を 15:00 へ動かしたいが、15:00 には別の自分の予約（上田）がある（時田は空いている）。
    確認へ進まず、ご自身のご予約を伝えて重ならない候補を出す。候補を押して「はい」で動く。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, moving, other = await _two_own_reservations(sessions, ids)
        sent = await _ask_change(sessions, uid, moving, "15:00", "明日の15時に変更したい")
        text = _text(sent)
        state = await _state(sessions, uid)
        found = _candidates(state)
        still = await _get(sessions, moving)
        assert _start_label(still) == "12/23 13:00"
        assert _OWN in text and "12/23(水) 15:00〜16:00" in text and "上田" in text, text
        assert not any(word in text for word in _SAYS_TAKEN), text
        assert found and _overlapping(found, TOMORROW, "15:00", "16:00") == [], found

        sent = await _tap_at(sessions, uid, _now(10, 16), _buttons(sent)[0]["data"])
        sent, _ = await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        moved = await _get(sessions, moving)
        kept = await _get(sessions, other)

    assert f"{moved.start_time.astimezone(JST):%H:%M}" == found[0]["start"], _text(sent)
    assert _start_label(kept) == "12/23 15:00", "別のご予約は動かない"


@pytest.mark.asyncio
async def test_moving_onto_another_own_reservation_without_other_slots_that_day():
    """その日に重ならない枠が無い。ご自身のご予約を伝え、変えたい所を聞く。今の予約はそのまま。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        day_after = TOMORROW.replace(day=25)
        moving = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "13:00", 60, menus["muscle"])
        await _reserve(sessions, patient_id, ids["ueda"], day_after, "15:00", 60, menus["muscle"])
        await _day_busy(sessions, ids["tokita"], ("15:00", "16:00"), day=day_after)
        await _block(sessions, ids["ueda"], day_after, "09:00", "15:00")
        await _block(sessions, ids["ueda"], day_after, "16:00", "21:00")
        sent = await _ask_change(sessions, uid, moving, "15:00", "25日の15時に変更したい", day=day_after)
        kept = await _get(sessions, moving)

    text = _text(sent)
    assert _OWN in text and "12/25(金) 15:00〜16:00" in text, text
    assert not any(word in text for word in ("満席", "いっぱい", "埋まって", "埋まり", "空きがなくなり")), text
    assert _start_label(kept) == "12/23 13:00" and kept.status == "CONFIRMED"


@pytest.mark.asyncio
async def test_yes_to_a_change_after_another_own_reservation_was_made_there():
    """変更の確認のあと「はい」の前に、動かし先に別の自分の予約が入った。動かさず、二重の予約にしない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        moving = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "13:00", 60, menus["muscle"])
        sent = await _ask_change(sessions, uid, moving, "15:00", "明日の15時に変更したい")
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        sent, _ = await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        state = await _state(sessions, uid)
        kept = await _get(sessions, moving)

    text = _text(sent)
    assert _start_label(kept) == "12/23 13:00", "動かさない"
    assert _OWN in text and "12/23(水) 15:00〜16:00" in text, text
    assert "そのまま" in text, "今のご予約が残っていることを伝える"
    assert not any(word in text for word in _SAYS_TAKEN), text
    assert _overlapping(_candidates(state), TOMORROW, "15:00", "16:00") == []


@pytest.mark.asyncio
async def test_shifting_a_reservation_inside_its_own_time_is_still_allowed():
    """13:00 → 13:30（今の自分の枠と重なる）は、今までどおり動く（F1）。ご自身のご予約の案内は出さない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, moving, _other = await _two_own_reservations(sessions, ids)
        sent = await _ask_change(sessions, uid, moving, "13:30", "13時半に変更したい")
        assert _OWN not in _text(sent)
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        moved = await _get(sessions, moving)

    assert _start_label(moved) == "12/23 13:30"


@pytest.mark.asyncio
async def test_change_candidates_of_a_day_never_overlap_another_own_reservation():
    """時刻を言わない「明日の午後に変更」の候補にも、別の自分の予約と重なる枠を混ぜない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        moving = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "10:00", 60, menus["muscle"])
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        await _day_busy(sessions, ids["tokita"], ("10:00", "11:00"), ("15:00", "17:00"), day=TOMORROW)
        await _set_state_at(
            sessions, uid, _now(10, 15), "autopilot_change_datetime", {"autopilot_change_reservation_id": moving}
        )
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の午後に変更したい",
            {"intent": "change", "date": TOMORROW.isoformat(), "constraints": ["window:12:00-18:00"]},
        )
        found = _candidates(await _state(sessions, uid))

    assert found, _text(sent)
    assert _overlapping(found, TOMORROW, "15:00", "16:00") == [], found


# ─── 完了の文：確認の文と同じ事実を1行で ───


@pytest.mark.asyncio
async def test_the_confirmed_reply_has_date_weekday_start_minutes_and_practitioner():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids)
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の15時から時田先生で60分お願いします", _new("15:00", day=TOMORROW)
        )
        sent, _ = await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        booked = _booked(await _reservations(sessions, patient_id), TOMORROW)

    text = _text(sent)
    assert booked == ["15:00-16:00"], text
    assert "ご予約を確定しました" in text and "ご来院をお待ちしております" in text, text
    line = next((row for row in text.splitlines() if "12/23(水)" in row), "")
    assert all(word in line for word in ("15:00", "60分", "担当: 見本 時田")), "1行にまとめる：" + text


@pytest.mark.asyncio
async def test_the_confirmed_reply_after_the_usual_practitioner_was_chosen_by_the_program():
    """担当を言わなかった人にも、確定した担当の名前を書く（いつもの担当で取った）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の15時から60分でお願いします", _usual("15:00", date=TOMORROW.isoformat())
        )
        sent, _ = await _press_at(sessions, uid, _now(10, 16), sent, "はい")

    text = _text(sent)
    assert "ご予約を確定しました" in text, text
    assert all(word in text for word in ("12/23(水)", "15:00", "60分", "担当: 見本 時田")), text


@pytest.mark.asyncio
async def test_the_confirmed_reply_keeps_the_date_even_when_the_yes_carries_an_inherited_date():
    """「はい」の読み取りが前の文の日付を引き継いだ印（date_inherited）を持っていても、確定した日付は消さない。"""
    from app.api.line import _compose_autopilot_reply, _done_context

    start = datetime.combine(TOMORROW, time(15, 0), tzinfo=JST)
    for situation in ("confirmed", "change_done", "cancel_done"):
        text = await _compose_autopilot_reply(
            situation,
            _done_context(start, start.replace(hour=16), "見本 時田"),
            {"date_inherited": True, "time_inherited": True},
        )
        assert all(word in text for word in ("12/23(水)", "15:00", "60分", "担当: 見本 時田")), (situation, text)


@pytest.mark.asyncio
async def test_the_change_done_reply_has_the_new_date_weekday_start_minutes_and_practitioner():
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        moving = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "13:00", 60, menus["muscle"])
        sent = await _ask_change(sessions, uid, moving, "15:00", "明日の15時に変更したい")
        sent, _ = await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        moved = await _get(sessions, moving)

    text = _text(sent)
    assert _start_label(moved) == "12/23 15:00", text
    assert "ご予約を変更しました" in text and "ご来院をお待ちしております" in text, text
    line = next((row for row in text.splitlines() if "12/23(水)" in row), "")
    assert all(word in line for word in ("15:00", "60分", "担当: 見本 時田")), text


@pytest.mark.parametrize("situation", ["confirmed", "change_done", "cancel_done"])
def test_a_done_reply_that_lost_a_fact_is_rejected(situation):
    """言い回しを整えた文から、完了の文に足した事実（月日と曜日・開始・分数・担当）のどれが落ちても、骨格に戻る。"""
    from app.api.line import _done_context

    start = datetime.combine(TOMORROW, time(15, 0), tzinfo=JST)
    plan = done_plan(situation, _done_context(start, start.replace(hour=16), "見本 時田"))
    text = plan.render()
    assert not plan.rejects(text), text
    for lost in ("12/23(水)", "15:00", "60分", "見本 時田"):
        assert plan.rejects(text.replace(lost, "")), f"{lost} が落ちても通った"


async def _cancel_first(sessions, uid, reservation_id: int):
    """キャンセルしたいと言い、確かめに「はい」（複数あれば先に選ぶ）。"""
    sent, _ = await _say_at(
        sessions, uid, _now(10, 15), "予約をキャンセルしたいです", {"intent": "cancel", "has_reservation_intent": True}
    )
    if (await _state(sessions, uid))["mode"] == "autopilot_cancel_select":
        data = next(
            item["data"] for item in _buttons(sent) if str(reservation_id) in item["data"]
        )
        sent = await _tap_at(sessions, uid, _now(10, 15), data)
    sent, _ = await _press_at(sessions, uid, _now(10, 16), sent, "はい")
    return sent


@pytest.mark.asyncio
async def test_the_cancel_done_reply_has_what_was_cancelled():
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 40, menus["muscle"])
        sent = await _cancel_first(sessions, uid, own)
        row = await _get(sessions, own)

    text = _text(sent)
    assert row.status == "CANCELLED", text
    assert "キャンセルしました" in text, text
    assert all(word in text for word in ("12/23(水)", "15:00", "40分", "担当: 見本 上田")), text


@pytest.mark.asyncio
async def test_the_reply_to_cancelling_both_has_what_was_cancelled_for_each():
    """2件をまとめて取り消したとき（確認は1回・オーナーの判断 Q04・CD62）、完了の文に2件とも日時・分数・担当が残る。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        first = await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 40, menus["muscle"])
        second = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "18:00", 60, menus["muscle"])
        for said in ("予約をキャンセルしたいです", "両方です"):
            sent, _ = await _say_at(
                sessions, uid, _now(10, 15), said, {"intent": "cancel", "has_reservation_intent": True}
            )
        sent, _ = await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        rows = [await _get(sessions, first), await _get(sessions, second)]

    text = _text(sent)
    assert [row.status for row in rows] == ["CANCELLED", "CANCELLED"], text
    assert "12/23(水) 15:00〜15:40（40分・担当: 見本 上田）" in text, text
    assert "12/23(水) 18:00〜19:00（60分・担当: 見本 時田）" in text and "キャンセルしました" in text, text


# ─── スタッフの止め：「はい」の時点で止まっていた ───


@pytest.mark.asyncio
@pytest.mark.parametrize("day", [TODAY, TOMORROW])
async def test_yes_after_staff_stopped_the_time_is_not_told_as_taken(day):
    """確認のあと「はい」の前に、スタッフがその時間を止めた（D15）。予約は作らない。埋まった・空きがなくなったとは言わず、
    「承れなくなりました」と伝えて今までどおり近い候補を出す（D9・CD25・CD29）。止めた理由は言わない（CD22）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids)
        sent = await _ask(
            sessions, uid, _now(10, 15), "15時から時田先生で60分お願いします", _new("15:00", day=day)
        )
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _text(sent)
        await _stop(sessions, ids["tokita"], day, "15:00", "16:00", "枠オサエ")
        sent, _ = await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        state = await _state(sessions, uid)
        booked = _booked(await _reservations(sessions, patient_id), day)

    text = _text(sent)
    assert booked == [], "止めている時間には入れない（D15）"
    assert "15:00" in text and "承れなくなりました" in text, text
    assert not any(word in text for word in ("満席", "いっぱい", "埋まって", "埋まり", "空きがなくなり")), text
    assert not any(word in text for word in _REASONS), text
    assert _candidates(state), text


@pytest.mark.parametrize("situation", ["slot_taken", "offer_alternatives", "no_candidates"])
def test_the_fixed_sentences_never_say_taken_or_full(situation):
    """AI が使えないときの決まった文も、取れない理由を「満席」「埋まりました」と決めつけない（止め・近すぎる時刻でも出る。CD25・CD29）。"""
    candidate = {"date": TOMORROW.isoformat(), "start": "15:00", "end": "16:00", "practitioner_name": "見本 時田", "label": "12/23(水) 15:00〜（担当: 見本 時田）"}
    for context in ({}, {"alternatives": [candidate]}):
        text = _fallback(situation, context)
        assert not any(word in text for word in ("満席", "いっぱい", "埋まって", "埋まり")), text
