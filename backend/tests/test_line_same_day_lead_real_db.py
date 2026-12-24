"""LINE自動予約：今日の予約は受け取った時刻の15分後から（正解 A11・オーナー 2026-12-19）と、
施術時間を5分刻みで受ける（Claude Code が決めたこと CD43）を、本物の PostgreSQL で固定する。

決めごと（正解の一覧 A11）：今日の予約は、その LINE を受け取った時刻の15分後から始まる枠を案内し、取る
（10:15 に受け取ったら 10:30〜）。15分後より前に始まる枠は、空いていても案内しない・取らない。
理由：いきなりの予約だと、スタッフが気づかずに驚くことがあるため。

見るのは返信の文面ではなく、予約ボード（reservations）と会話の状態。
「いま」は _received_at で固定する（テストを回した時刻で答えが変わらないように）。
AIの読み取りだけは「正しく読めた」ときの値に固定する。スタッフの予約表・ホットペッパーの動きは
tests/test_reservations.py 側で、この規則を受けないことを確かめている。
"""
from __future__ import annotations

from datetime import date, datetime, time
from urllib.parse import parse_qs

import pytest

from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _reserve, _setup
from tests.test_line_change_cancel_real_db import _at, _buttons, _patient, _reservation, _set_state, clinic, tap
from tests.test_line_change_cancel_real_db import _state as _state_at_real_clock
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_menu_real_db import _reservations
from tests.test_line_time_date_real_db import _received_at

# 祝日でない火曜日。「今日」はこの日の何時か、を _received_at で決める。
TODAY = date(2026, 12, 22)
YES = {"intent": "other", "polarity": "affirmative", "has_reservation_intent": False}

# 「空きが無い」「いっぱい」の言い方。近すぎる時刻・閉院間際は、空きが無いのではない（正解 D9・Claude Code が決めたこと CD25）
_SAYS_FULL = ("空きがございません", "満席", "いっぱい", "埋まって", "埋まり")


def _now(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(TODAY.year, TODAY.month, TODAY.day, hour, minute, second, tzinfo=JST)


# 会話の状態を読むだけでも「最後に動いた時刻」を書き込む。いまの時計で書くと、次の返信で
# 「時間がたちすぎた」と読まれるので、状態を見るときも最後に送った時刻に合わせる。
_CLOCK: dict = {"now": None}


async def _say_at(sessions, uid, moment, text, parse=None):
    _CLOCK["now"] = moment
    with _received_at(moment):
        return await say(sessions, uid, text, parse)


async def _press_at(sessions, uid, moment, sent, label, parse=None):
    _CLOCK["now"] = moment
    with _received_at(moment):
        return await press(sessions, uid, sent, label, parse)


async def _tap_at(sessions, uid, moment, data):
    _CLOCK["now"] = moment
    with _received_at(moment):
        return await tap(sessions, uid, data)


async def _set_state_at(sessions, uid, moment, mode, draft):
    _CLOCK["now"] = moment
    with _received_at(moment):
        await _set_state(sessions, uid, mode, draft)
        await _state_at_real_clock(sessions, uid)  # 最後に動いた時刻を、この時計で書く


async def _state(sessions, uid):
    with _received_at(_CLOCK["now"]):
        return await _state_at_real_clock(sessions, uid)


def _new(time_text: str | None, **extra) -> dict:
    parse = {
        "intent": "new",
        "date": TODAY.isoformat(),
        "duration_minutes": 60,
        "menu_name": "マッスルセラピー",
        "practitioner": "時田",
        **extra,
    }
    if time_text:
        parse["time"] = time_text
    return parse


async def _start(sessions, ids):
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    await _reserve(sessions, patient_id, ids["tokita"], date(2026, 12, 1), "10:00", 60, menus["muscle"], menus["self_pay_color"])
    return uid, patient_id, menus


def _booked_starts(reservations, patient_id: int | None = None) -> list[str]:
    return sorted(r.start_time.astimezone(JST).strftime("%m-%d %H:%M") for r in reservations)


# ─── 言われた時刻ちょうど ───


@pytest.mark.asyncio
async def test_a_time_exactly_15_minutes_ahead_is_confirmed_and_booked():
    """10:15 に「今日の10時30分」：ちょうど15分後は取れる。確認が出て、「はい」で予約になる。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の10時30分でお願いします", _new("10:30"))
        state = await _state(sessions, uid)
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == TODAY]

    assert state["mode"] == "autopilot_booking_confirm"
    assert "10:30" in _text(sent)
    assert _booked_starts(booked) == ["12-22 10:30"]


@pytest.mark.asyncio
async def test_a_time_inside_the_lead_is_answered_from_the_earliest_start_and_never_booked():
    """10:15 に「今日の10時20分」：10:20 は取らない・確認に出さない。最早の 10:30〜 を1つ案内して確認する（CD23・CD35）。
    近すぎるだけで空いていないのではないので、「空きがございません」「満席」とは言わない（A96・CD23・CD25）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の10時20分でお願いします", _new("10:20"))
        state = await _state(sessions, uid)
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == TODAY]

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "10:20" in text and "承れません" in text and "10:30〜" in text, text
    assert (state["draft"].get("autopilot_offer") or {}).get("candidates") in (None, []), "候補ボタンは並べない"
    assert not any(word in text for word in _SAYS_FULL), text
    assert booked == []


@pytest.mark.asyncio
async def test_a_time_already_past_today_is_not_taken_even_if_free():
    """10:15 に「今日の9時」：過ぎた時刻（A7）。空いていても取らない。最早の 10:30〜 を案内して確認する（CD23）。「はい」の前に予約は無い。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の9時でお願いします", _new("09:00"))
        state = await _state(sessions, uid)
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == TODAY]

    assert "10:30〜" in _text(sent), _text(sent)
    assert booked == []
    assert not any(word in _text(sent) for word in _SAYS_FULL)


@pytest.mark.asyncio
async def test_a_time_asked_among_the_offered_candidates_is_also_held_to_the_lead():
    """候補を出している途中で「10時20分は？」（D4・D10 の経路）。10:15 受信なら 10:20 を先頭に出さない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        await _say_at(sessions, uid, _now(10, 15), "今日の午後お願いします", _new(None, constraints=["window:12:00-18:00"]))
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "10時20分は空いてますか？", {"intent": "new", "time": "10:20"})
        offer = (await _state(sessions, uid))["draft"]["autopilot_offer"]

    starts = [c["start"] for c in offer["candidates"]]
    assert starts and min(starts) >= "10:30", starts
    assert not any(word in _text(sent) for word in _SAYS_FULL), _text(sent)


@pytest.mark.asyncio
async def test_a_day_asked_without_a_time_offers_only_from_the_earliest_start():
    """10:15 に「今日お願いします」（時刻なし）：候補は 10:30 以降。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日お願いします", _new(None))
        state = await _state(sessions, uid)

    candidates = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    starts = [c["start"] for c in candidates]
    if starts:
        assert min(starts) >= "10:30", starts
    assert "10:20" not in _text(sent) and "10:15" not in _text(sent)


@pytest.mark.asyncio
async def test_tomorrow_is_not_held_to_the_lead():
    """明日の朝一番は、今の時刻に関わらず取れる（A11 は今日だけ）。"""
    tomorrow = date(2026, 12, 23)
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の9時でお願いします", _new("09:00", date=tomorrow.isoformat()),
        )
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_booking_confirm"
    assert "09:00" in _text(sent)


# ─── 「はい」の時点（CD31・CD29） ───


@pytest.mark.asyncio
async def test_yes_a_few_minutes_later_still_books_the_slot_announced_15_minutes_ahead():
    """10:15 に 10:30 を案内。10:22 の「はい」は、案内から15分あったので予約になる（「はい」の時刻では数え直さない）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の10時30分でお願いします", _new("10:30"))
        await _press_at(sessions, uid, _now(10, 22), sent, "はい")
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == TODAY]

    assert _booked_starts(booked) == ["12-22 10:30"]


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [(10, 30), (10, 31), (10, 40)])
async def test_yes_after_the_announced_start_has_passed_does_not_book(late):
    """10:15 に 10:30 を案内したが、「はい」が 10:30 以降に届いた。予約は作らず、確定したと書かない。
    「埋まりました」とも言わず、「お時間が近くなりましたので、改めてご案内します」と、新しい最早から案内し直す（CD29）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の10時30分でお願いします", _new("10:30"))
        later, _ = await _press_at(sessions, uid, _now(*late), sent, "はい")
        state = await _state(sessions, uid)
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == TODAY]

    text = _text(later)
    assert booked == []
    assert "お時間が近くなりました" in text, text
    assert "承りました" not in text and "確定" not in text
    assert not any(word in text for word in _SAYS_FULL), text
    candidates = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    floor = f"{late[0]:02d}:{late[1] + 15:02d}"
    assert all(c["start"] >= floor for c in candidates), (candidates, floor)


@pytest.mark.asyncio
async def test_a_button_chosen_candidate_is_also_checked_when_yes_arrives_late():
    """10:15 に候補を出し、ボタンで 10:30 を選び、「はい」が 10:40 に届いた（候補を選ぶ道の確定の直前）。予約は作らない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "今日お願いします", _new(None, constraints=["window:10:00-18:00"])
        )
        first = next(button for button in _buttons(sent) if parse_qs(button["data"])["index"] == ["1"])
        confirm = await _tap_at(sessions, uid, _now(10, 16), first["data"])
        later, _ = await _press_at(sessions, uid, _now(10, 40), confirm, "はい")
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == TODAY]

    assert booked == []
    assert "お時間が近くなりました" in _text(later), _text(later)


@pytest.mark.asyncio
async def test_closing_time_with_no_slot_left_is_not_said_as_full():
    """20:30 に「今日お願いします」：15分後ルールで今日の枠が無い。「満席」「いっぱい」とは言わない（D9・CD25）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(20, 30), "今日お願いします", _new(None))
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == TODAY]

    assert booked == []
    assert not any(word in _text(sent) for word in _SAYS_FULL), _text(sent)


# ─── 変更（CD33） ───


@pytest.mark.asyncio
async def test_moving_a_reservation_into_the_lead_today_is_not_applied():
    """今日 12:00 の予約を、10:15 に「10時20分に変更」：動かさず、10:30 以降の候補を出す。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], TODAY, "12:00", 60, menus["muscle"], menus["self_pay_color"])
        await _set_state_at(sessions, uid, _now(10, 14), "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "10時20分に変更したいです",
            {"intent": "change", "date": TODAY.isoformat(), "time": "10:20"},
        )
        state = await _state(sessions, uid)
        moved = await _reservation(sessions, own)

    assert state["mode"] != "autopilot_change_confirm"
    assert moved.start_time.astimezone(JST) == _at(TODAY, "12:00")
    candidates = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    assert all(c["start"] >= "10:30" for c in candidates), candidates
    assert not any(word in _text(sent) for word in _SAYS_FULL), _text(sent)


@pytest.mark.asyncio
async def test_changing_only_the_length_of_a_reservation_starting_soon_is_not_blocked():
    """今日 10:20 開始の予約（10:15 時点で5分後）を、開始そのままで30分に変える：A11 は当てない。確認まで進む。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], TODAY, "10:20", 60, menus["muscle"], menus["self_pay_color"])
        await _set_state_at(sessions, uid, _now(10, 14), "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "10時20分からのままで30分にしてください",
            {"intent": "change", "date": TODAY.isoformat(), "time": "10:20", "duration_minutes": 30},
        )
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)


@pytest.mark.asyncio
async def test_yes_to_a_change_after_the_new_start_has_passed_does_not_move_it():
    """10:15 に 10:30 への変更を確認。「はい」が 10:40 に届いた：動かさない（A7）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], TODAY, "12:00", 60, menus["muscle"], menus["self_pay_color"])
        await _set_state_at(sessions, uid, _now(10, 14), "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "10時30分に変更したいです",
            {"intent": "change", "date": TODAY.isoformat(), "time": "10:30"},
        )
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm"
        await _press_at(sessions, uid, _now(10, 40), sent, "はい")
        moved = await _reservation(sessions, own)

    assert moved.start_time.astimezone(JST) == _at(TODAY, "12:00")


# ─── 5分刻み（CD43） ───


@pytest.mark.asyncio
async def test_45_minutes_is_accepted_for_a_variable_menu():
    """「マッスルセラピーで45分」：登録の刻みが10分でも、LINE では5分刻みで受ける（CD43）。45分の確認が出て、予約になる。"""
    day = date(2026, 12, 23)
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の10時からマッスルセラピーを45分でお願いします",
            _new("10:00", date=day.isoformat(), duration_minutes=45),
        )
        state = await _state(sessions, uid)
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == day]

    assert state["mode"] == "autopilot_booking_confirm", _text(sent)
    assert "10:45" in _text(sent)
    assert len(booked) == 1
    assert int((booked[0].end_time - booked[0].start_time).total_seconds() // 60) == 45


@pytest.mark.asyncio
async def test_under_20_minutes_is_still_raised_to_20():
    """5分刻みにしても、下限20分（X6）は変えない。「10分で」は20分。"""
    day = date(2026, 12, 23)
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の10時からマッスルセラピーを10分でお願いします",
            _new("10:00", date=day.isoformat(), duration_minutes=10),
        )
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == day]

    assert all(int((r.end_time - r.start_time).total_seconds() // 60) >= 20 for r in booked), booked


# ─── LINE 以外は変えない（CD28）と、AI へ渡す事実 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["PHONE", "WALK_IN", "HOTPEPPER"])
async def test_staff_and_hotpepper_reservations_can_still_be_made_5_minutes_ahead(channel):
    """スタッフの予約表（電話・来院）とホットペッパーは、5分後の予約もこれまでどおり入る。15分の決まりは LINE の道だけ。
    スタッフ画面の予約の変更（reschedule_reservation）も、直近へ動かせる。"""
    from app.schemas.reservation import ReservationCreate
    from app.services.reservation_service import create_reservation, reschedule_reservation

    async with clinic() as (sessions, ids):
        with _received_at(_now(10, 15)):
            async with sessions() as db:
                created = await create_reservation(
                    db,
                    ReservationCreate(
                        practitioner_id=ids["tokita"],
                        start_time=_at(TODAY, "10:20"),
                        end_time=_at(TODAY, "11:20"),
                        channel=channel,
                    ),
                    reject_conflicts=True,
                )
                await db.commit()
                moved = await reschedule_reservation(
                    db, created["id"], _at(TODAY, "10:25"), _at(TODAY, "11:25"), ids["tokita"],
                )
                await db.commit()

    assert created["id"]
    assert moved is not None


@pytest.mark.asyncio
async def test_the_plain_find_best_practitioner_is_unchanged_for_hp_and_web_chat():
    """HP予約・Web チャットが使う find_best_practitioner は、今日の10:20（15分より前）でも担当を返す。"""
    from app.services.slot_scorer import find_best_practitioner

    async with clinic() as (sessions, _ids):
        with _received_at(_now(10, 15)):
            async with sessions() as db:
                practitioner, *_ = await find_best_practitioner(db, TODAY, time(10, 20), 60)

    assert practitioner is not None


@pytest.mark.asyncio
async def test_clinic_context_tells_the_earliest_start_to_the_ai():
    """AI へ渡す院の事実に、今日は何時から案内できるかが入る。入れないと、AI が現在時刻から数えて話す。"""
    from app.services.clinic_context import build_clinic_context, format_clinic_context_for_prompt

    async with clinic() as (sessions, _ids):
        with _received_at(_now(10, 15)):
            async with sessions() as db:
                context = await build_clinic_context(db)

    assert context["same_day_earliest_start"] == "10:30"
    prompt = format_clinic_context_for_prompt(context)
    assert "10:30" in prompt and "それより前" in prompt


@pytest.mark.asyncio
async def test_asking_about_today_near_closing_does_not_hand_the_ai_a_full_house():
    """20:30 に「今日の空きは？」の事実：候補が無い理由は、閉院が近いこと（満席ではない）。"""
    from app.services.line_facts import collect_question_facts

    async with clinic() as (sessions, _ids):
        with _received_at(_now(20, 30)):
            async with sessions() as db:
                facts = await collect_question_facts(
                    db, "今日空いてますか？", {"date": TODAY.isoformat(), "duration_minutes": 60},
                )

    assert facts is not None and facts["category"] == "availability"
    assert facts["available_candidates"] == []
    assert "満席" in facts["no_slot_today_reason"] and "ではない" in facts["no_slot_today_reason"]
    assert facts["same_day_earliest_start"] == "20:45"
