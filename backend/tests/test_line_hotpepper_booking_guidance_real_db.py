"""LINE自動予約：ホットペッパーから来た予約は、LINE では動かさず・消さず、ホットペッパーか電話へ案内する。
本物の PostgreSQL と実際のメッセージ処理で固定する（正解 F14・G6・X1・Q04・CD61・CD62・CD63）。

- ホットペッパーの予約＝channel が HOTPEPPER、または手で入れた予約にホットペッパーの予約番号（source_ref）が
  紐づいたもの（CD61）。枠を押さえた印（hotpepper_synced）だけの予約は、院の予約なので今までどおり
- 見るのは、予約表（1つも変わっていない）・会話の状態（途中の手続きが残らない）・送った文
"""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from app.api import line
from app.models.notification_log import NotificationLog
from app.models.practitioner import Practitioner
from app.models.reservation import Reservation
from app.services import line_autopilot_stop
from app.services.clinic_context import format_date_jp
from app.services.hotpepper_booking_guard import HotpepperBookingError, is_hotpepper_booking
from app.services.reservation_service import change_reservation_menu, reschedule_reservation
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _reservations_of, _setup, _text
from tests.test_line_change_cancel_real_db import (
    UEDA,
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

GUIDE = "ホットペッパーからのご予約のため、変更・キャンセルはホットペッパーかお電話でお願いいたします"
NO = {"intent": "other", "polarity": "negative", "has_reservation_intent": False}
_KEPT = ("status", "start_time", "end_time", "practitioner_id", "menu_id", "color_id", "notes")


async def _link(sessions, reservation_id: int, how: str = "mail") -> None:
    """予約をホットペッパーの予約にする。mail＝予約メールで入った／linked＝手で入れた予約に予約番号が紐づいた。"""
    values = {"source_ref": f"BE{uuid4().hex[:8].upper()}"}
    if how == "mail":
        values["channel"] = "HOTPEPPER"
    else:
        values |= {"channel": "PHONE", "hotpepper_synced": True}
    async with sessions() as db:
        await db.execute(update(Reservation).where(Reservation.id == reservation_id).values(**values))
        await db.commit()


async def _hp(sessions, patient_id, practitioner_id, day, start="10:00", minutes=60, how="mail") -> int:
    reservation_id = await _book(sessions, patient_id, practitioner_id, day, start, minutes)
    await _link(sessions, reservation_id, how)
    return reservation_id


async def _facts(sessions, reservation_id: int) -> dict:
    found = await _reservation(sessions, reservation_id)
    return {key: getattr(found, key) for key in _KEPT}


async def _notices(sessions, event_type: str) -> list[NotificationLog]:
    async with sessions() as db:
        return list(
            (await db.execute(select(NotificationLog).where(NotificationLog.event_type == event_type))).scalars()
        )


def _when(day: date, start: str = "10:00") -> str:
    """案内に出す、どの予約か（日付・曜日・時刻）。"""
    return f"{format_date_jp(day)} {start}"


def _said(day: date) -> str:
    return f"{day.month}/{day.day}"


def _wish(intent: str, day: date | None = None, at: str | None = None, **more) -> dict:
    parsed = {"intent": intent, **more}
    if day:
        parsed["date"] = day.isoformat()
    if at:
        parsed["time"] = at
    return parsed


def _assert_guided(sent: list[dict], *when: str) -> str:
    text = _text(sent)
    assert GUIDE in text, text
    for stamp in when:
        assert stamp in text, text
    assert text.count(GUIDE) == 1, text
    return text


async def _assert_nothing_pending(sessions, uid: str) -> None:
    state = await _state(sessions, uid)
    left = {key: value for key, value in state["draft"].items() if "cancel" in key or "change" in key}
    assert state["mode"] == "idle" and not left, state


# ─── CD61：ホットペッパーの予約かの見分け（1つの関数だけで決める） ───


@pytest.mark.parametrize(
    "channel, source_ref, synced, expected",
    [
        ("HOTPEPPER", "BE12345678", False, True),
        ("HOTPEPPER", None, False, True),
        ("PHONE", "BE12345678", True, True),
        ("WALK_IN", "BE12345678", False, True),
        ("LINE", "12345678", True, True),  # LINE の予約に、あとからホットペッパーの予約番号が紐づいた
        ("LINE", "line:01HX", False, False),
        ("LINE", "LINE:mihon-1", False, False),
        ("LINE", None, False, False),
        ("PHONE", None, False, False),
        ("PHONE", "", False, False),
        ("PHONE", "  ", False, False),
        ("PHONE", None, True, False),  # 枠を押さえただけ
        ("LINE", "line:01HX", True, False),
        ("PHONE", "DEMO-001", False, False),
        ("WEB", "STG-001", False, False),
    ],
)
def test_which_bookings_came_from_hotpepper(channel, source_ref, synced, expected):
    booking = SimpleNamespace(channel=channel, source_ref=source_ref, hotpepper_synced=synced)
    assert is_hotpepper_booking(booking) is expected


def test_a_reservation_without_those_columns_is_not_hotpepper():
    assert is_hotpepper_booking(SimpleNamespace(id=1)) is False
    assert is_hotpepper_booking(MagicMock()) is False
    assert is_hotpepper_booking(None) is False


# ─── F14・G6：1件だけの人。どの言い方でも案内だけ ───


def _one_booking_words(day: date) -> dict[str, tuple[str, dict]]:
    other = day + timedelta(days=1)
    return {
        "cancel": ("予約をキャンセルしたいです", _wish("cancel")),
        "cancel_when": (f"{_said(day)}の10時の予約をキャンセルしたいです", _wish("cancel", day, "10:00")),
        "cannot_come": (f"{_said(day)}の予約、行けなくなりました", _wish("cancel", day)),
        "cancel_all": ("全部キャンセルしてください", _wish("cancel")),
        "change": ("予約を変更したいです", _wish("change")),
        "change_to": (f"{_said(day)}の予約を15時に変更したいです", _wish("change", day, "15:00")),
        "change_day": (f"{_said(other)}の13時に変更してください", _wish("change", other, "13:00")),
        "later": ("30分だけ遅らせてください", _wish("change")),
        "earlier": ("予約を30分早めてください", _wish("change")),
        "later_no_amount": (f"{_said(day)}の予約を遅くしたいです", _wish("change", day)),
        "shorter": ("予約を30分に短くしてください", _wish("change", duration_minutes=30)),
        "longer": ("施術時間を90分に延ばしてください", _wish("change", duration_minutes=90)),
        "staff": ("担当を上田先生に変更してください", _wish("change", practitioner=UEDA)),
        "menu": ("予約のメニューを変更したいです", _wish("change")),
        "word_only": ("変更", _wish("change")),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["mail", "linked"])
@pytest.mark.parametrize("wish", list(_one_booking_words(date(2026, 1, 1))))
async def test_a_hotpepper_booking_is_neither_moved_nor_cancelled(wish, how):
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        own = await _hp(sessions, patient_id, ids["tokita"], day, how=how)
        before = await _facts(sessions, own)
        words, parse = _one_booking_words(day)[wish]

        first = await send(sessions, uid, words, parse)
        await _assert_nothing_pending(sessions, uid)
        again = await send(sessions, uid, words, parse)  # 重ねて頼まれても、同じ案内

        assert await _facts(sessions, own) == before
        assert len(await _reservations_of(sessions, patient_id)) == 1
        await _assert_nothing_pending(sessions, uid)
    for sent in (first, again):
        text = _assert_guided(sent, _when(day))
        assert "よろしいですか" not in text and "このチャット" not in text, text
        assert not _buttons(sent)


@pytest.mark.asyncio
async def test_the_change_button_of_the_entry_menu_guides_too():
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        own = await _hp(sessions, patient_id, ids["tokita"], day)
        before = await _facts(sessions, own)
        entry = await send(sessions, uid, "予約/変更", _wish("new"))
        sent = await tap(sessions, uid, "action=entry&choice=change")
        assert await _facts(sessions, own) == before
        await _assert_nothing_pending(sessions, uid)
    assert _buttons(entry)
    _assert_guided(sent, _when(day))


@pytest.mark.asyncio
async def test_a_new_booking_right_after_the_guidance_is_taken_as_usual():
    """案内のあとの「じゃあ新しく予約したい」は、ふつうの新しい予約（途中の手続きを残さない）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        day, other = _day(5), _day(6)
        uid, patient_id = await _patient(sessions)
        own = await _hp(sessions, patient_id, ids["tokita"], day)
        await send(sessions, uid, f"{_said(day)}の10時の予約を変更したいです", _wish("change", day, "10:00"))
        sent = await send(
            sessions,
            uid,
            f"じゃあ{_said(other)}の15時に、新しく予約を取りたいです",
            _wish("new", other, "15:00"),
        )
        state = await _state(sessions, uid)
        assert (await _reservation(sessions, own)).status == "CONFIRMED"
    text = _text(sent)
    assert GUIDE not in text and text, text
    assert state["mode"] in line._NEW_BOOKING_MODES, (state, text)
    assert state["draft"].get("date") == other.isoformat(), state


@pytest.mark.asyncio
async def test_bookings_only_held_on_hotpepper_are_cancelled_as_before():
    """枠を押さえた印だけの予約は院の予約。取り消せて、枠を空ける知らせも出る（CD61・CD68）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        async with sessions() as db:
            await db.execute(update(Reservation).where(Reservation.id == own).values(hotpepper_synced=True))
            await db.commit()
        await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
        await send(sessions, uid, "はい", YES)
        assert (await _reservation(sessions, own)).status == "CANCELLED"
        assert [n.reservation_id for n in await _notices(sessions, "hotpepper_release_slot")] == [own]


# ─── X1・CD62：2件以上。一覧にはホットペッパーの予約も出し、選ばれたら案内 ───


async def _mixed(sessions, ids) -> tuple[str, int, date, date, int, int]:
    """ホットペッパーの予約（先の日 10:00）と、LINE の予約（あとの日 15:00）。"""
    first, second = sorted((_day(5), _day(8)))
    uid, patient_id = await _patient(sessions)
    own_hp = await _hp(sessions, patient_id, ids["tokita"], first)
    own_line = await _book(sessions, patient_id, ids["ueda"], second, "15:00")
    return uid, patient_id, first, second, own_hp, own_line


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["button", "number", "date"])
@pytest.mark.parametrize("what", ["cancel", "change"])
async def test_the_list_has_the_hotpepper_booking_and_picking_it_guides(what, answer):
    words = {"cancel": "予約をキャンセルしたいです", "change": "予約を変更したいです"}[what]
    async with clinic() as (sessions, ids):
        uid, _patient_id, first, second, own_hp, own_line = await _mixed(sessions, ids)
        listed = await send(sessions, uid, words, _wish(what))
        if answer == "button":
            sent = await tap(sessions, uid, f"action={what}_select&reservation_id={own_hp}")
        elif answer == "number":
            sent = await send(sessions, uid, "1番", _wish("other", has_reservation_intent=False))
        else:
            sent = await send(sessions, uid, f"{_said(first)}の方です", _wish(what, first))
        await _assert_nothing_pending(sessions, uid)
        assert (await _reservation(sessions, own_hp)).status == "CONFIRMED"
        # もう一方は、そのあとふつうに選べる
        rest = await tap(sessions, uid, f"action={what}_select&reservation_id={own_line}")
        state = await _state(sessions, uid)
    assert _at(first, "10:00").strftime("%m/%d %H:%M") in [b.get("label") for b in _buttons(listed)]
    text = _assert_guided(sent, _when(first))
    assert "15:00" not in text, text
    assert GUIDE not in _text(rest)
    assert state["mode"] in {"autopilot_cancel_confirm", "autopilot_change_datetime"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse",
    [
        ("{d}の10時の予約をキャンセルしたいです", {"intent": "cancel", "time": "10:00"}),
        ("{d}の予約、行けなくなりました", {"intent": "cancel"}),
        ("{d}の10時の予約を変更したいです", {"intent": "change", "time": "10:00"}),
        ("{d}の予約を30分遅らせてください", {"intent": "change"}),
        ("{d}の予約を短くしたいです", {"intent": "change"}),
    ],
)
async def test_naming_the_hotpepper_booking_by_its_date_guides_without_asking_about_another(words, parse):
    async with clinic() as (sessions, ids):
        uid, _patient_id, first, _second, own_hp, own_line = await _mixed(sessions, ids)
        before = [await _facts(sessions, rid) for rid in (own_hp, own_line)]
        sent = await send(sessions, uid, words.format(d=_said(first)), {**parse, "date": first.isoformat()})
        assert [await _facts(sessions, rid) for rid in (own_hp, own_line)] == before
        await _assert_nothing_pending(sessions, uid)
    text = _assert_guided(sent, _when(first))
    assert "15:00" not in text and not _buttons(sent), text


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["cancel", "change"])
async def test_with_only_hotpepper_bookings_no_list_is_shown(what):
    words = {"cancel": "予約をキャンセルしたいです", "change": "予約を変更したいです"}[what]
    async with clinic() as (sessions, ids):
        first, second = sorted((_day(5), _day(8)))
        uid, patient_id = await _patient(sessions)
        await _hp(sessions, patient_id, ids["tokita"], first)
        await _hp(sessions, patient_id, ids["tokita"], second, "16:00", how="linked")
        sent = await send(sessions, uid, words, _wish(what))
        await _assert_nothing_pending(sessions, uid)
    _assert_guided(sent, _when(first), _when(second, "16:00"))
    assert not _buttons(sent)


# ─── 確認・候補を出したあとに、ホットペッパーの予約と紐づいた ───


@pytest.mark.asyncio
async def test_yes_to_a_cancel_question_checks_again():
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        asked = await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
        await _link(sessions, own, "linked")
        sent = await send(sessions, uid, "はい", YES)
        assert (await _reservation(sessions, own)).status == "CONFIRMED"
        assert not await _notices(sessions, "reservation_cancelled")
        assert not await _notices(sessions, "hotpepper_release_slot")
        await _assert_nothing_pending(sessions, uid)
    assert "よろしいですか" in _text(asked)
    _assert_guided(sent, _when(day))


@pytest.mark.asyncio
async def test_no_to_a_cancel_question_is_still_just_no():
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
        await _link(sessions, own, "linked")
        sent = await send(sessions, uid, "いいえ", NO)
        assert (await _reservation(sessions, own)).status == "CONFIRMED"
        await _assert_nothing_pending(sessions, uid)
    assert "残って" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["time", "menu"])
async def test_yes_to_a_change_question_checks_again(kind):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        day = _day()
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        if kind == "time":
            asked = await send(sessions, uid, f"{_said(day)}の15時に変更したいです", _wish("change", day, "15:00"))
        else:
            await send(sessions, uid, "予約を変更したいです", _wish("change"))
            await tap(sessions, uid, "action=change_item&item=menu")
            asked = await tap(sessions, uid, "action=change_menu&kind=consult")
        mode = (await _state(sessions, uid))["mode"]
        before = await _facts(sessions, own)
        await _link(sessions, own, "linked")
        sent = await send(sessions, uid, "はい", YES)
        assert mode == "autopilot_change_confirm", _text(asked)
        assert await _facts(sessions, own) == before
        assert not await _notices(sessions, "reservation_changed")
        await _assert_nothing_pending(sessions, uid)
    _assert_guided(sent, _when(day))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        "action=change_item&item=datetime",
        "action=change_item&item=practitioner",
        "action=change_menu&kind=consult",
        "practitioner",
        "15時にしてください",
        "上田先生にしてください",
    ],
)
async def test_an_answer_during_the_change_checks_again(answer):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        day = _day()
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        await send(sessions, uid, "予約を変更したいです", _wish("change"))
        before = await _facts(sessions, own)
        await _link(sessions, own, "linked")
        if answer == "practitioner":
            sent = await tap(sessions, uid, f"action=change_practitioner&id={ids['ueda']}")
        elif answer.startswith("action="):
            sent = await tap(sessions, uid, answer)
        elif answer.startswith("15時"):
            sent = await send(sessions, uid, answer, _wish("change", time="15:00") | {"time": "15:00"})
        else:
            sent = await send(sessions, uid, answer, _wish("change", practitioner=UEDA))
        assert await _facts(sessions, own) == before
        await _assert_nothing_pending(sessions, uid)
    _assert_guided(sent, _when(day))


@pytest.mark.asyncio
async def test_picking_a_candidate_of_the_change_checks_again():
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        await _book(sessions, None, ids["tokita"], day, "15:00")
        await _book(sessions, None, ids["ueda"], day, "15:00")
        offered = await send(sessions, uid, f"{_said(day)}の15時に変更したいです", _wish("change", day, "15:00"))
        picks = [b["data"] for b in _buttons(offered) if "action=pick" in str(b.get("data"))]
        assert picks, _text(offered)
        await _link(sessions, own)
        sent = await tap(sessions, uid, picks[0])
        await _assert_nothing_pending(sessions, uid)
    _assert_guided(sent, _when(day))


# ─── 最後の守り：予約を書き換える所の手前 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["reschedule", "menu"])
async def test_the_services_refuse_a_hotpepper_booking_only_for_line(what):
    async with clinic() as (sessions, ids):
        seed = await _setup(sessions)
        day = _day()
        _uid, patient_id = await _patient(sessions)
        own = await _hp(sessions, patient_id, ids["tokita"], day)
        before = await _facts(sessions, own)
        async with sessions() as db:
            with pytest.raises(HotpepperBookingError):
                if what == "reschedule":
                    await reschedule_reservation(
                        db, own, _at(day, "15:00"), _at(day, "16:00"), changed_by_line=True
                    )
                else:
                    menu_id = next(iter(m for m in seed.values() if isinstance(m, int)))
                    await change_reservation_menu(db, own, menu_id, None)
            await db.rollback()
        assert await _facts(sessions, own) == before
        if what == "reschedule":  # スタッフの予約表・ホットペッパーのメールの道は、今までどおり動かせる
            async with sessions() as db:
                await reschedule_reservation(db, own, _at(day, "15:00"), _at(day, "16:00"))
            assert (await _reservation(sessions, own)).start_time.astimezone(JST).strftime("%H:%M") == "15:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["cancel", "time", "menu", "both"])
async def test_a_booking_linked_just_before_the_write_is_not_touched(what):
    """［はい］の確かめのあと、書く直前にホットペッパーの予約と紐づいた。それでも書かずに案内する。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        day = _day()
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        other = await _book(sessions, patient_id, ids["ueda"], day, "18:00") if what == "both" else None
        if what == "cancel":
            await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
        elif what == "both":
            await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        elif what == "time":
            await send(sessions, uid, f"{_said(day)}の15時に変更したいです", _wish("change", day, "15:00"))
        else:
            await send(sessions, uid, "予約を変更したいです", _wish("change"))
            await tap(sessions, uid, "action=change_item&item=menu")
            await tap(sessions, uid, "action=change_menu&kind=consult")
        assert (await _state(sessions, uid))["mode"] in {"autopilot_cancel_confirm", "autopilot_change_confirm"}
        before = await _facts(sessions, own)

        async def link_then_pass(db, line_user_id):
            await _link(sessions, own, "linked")
            await line_autopilot_stop.ensure_not_stopped(db, line_user_id)

        with patch("app.api.line.ensure_not_stopped", new=link_then_pass):
            sent = await send(sessions, uid, "はい", YES)
        assert await _facts(sessions, own) == before
        if other:  # 1つでも書けなければ、どれも書かない（取り消したものと残したものを言い違えない）
            assert (await _reservation(sessions, other)).status == "CONFIRMED"
        else:
            await _assert_nothing_pending(sessions, uid)
        assert not await _notices(sessions, "reservation_cancelled")
        assert not await _notices(sessions, "reservation_changed")
    _assert_guided(sent, _when(day))


# ─── Q04・CD62：「両方キャンセル」 ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words",
    ["両方キャンセルしたいです", "全部キャンセルでお願いします", "2件ともキャンセルしてください", "２件ともキャンセルで"],
)
async def test_cancelling_all_takes_the_line_booking_and_guides_the_hotpepper_one(words):
    async with clinic() as (sessions, ids):
        uid, _patient_id, first, second, own_hp, own_line = await _mixed(sessions, ids)
        before = await _facts(sessions, own_hp)
        asked = await send(sessions, uid, words, _wish("cancel"))
        middle = [(await _reservation(sessions, rid)).status for rid in (own_hp, own_line)]
        done = await send(sessions, uid, "はい", YES)
        after = [(await _reservation(sessions, rid)).status for rid in (own_hp, own_line)]
        assert await _facts(sessions, own_hp) == before
        await _assert_nothing_pending(sessions, uid)
    text = _assert_guided(asked, _when(first))
    assert _at(second, "15:00").strftime("%Y/%m/%d %H:%M") in text and text.count("よろしいですか") == 1, text
    assert middle == ["CONFIRMED", "CONFIRMED"] and after == ["CONFIRMED", "CANCELLED"]
    told = _text(done)
    assert _when(second, "15:00") in told and "キャンセルしました" in told, told
    assert _when(first) not in told and "よろしいですか" not in told, told  # 取り消したと書かない


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["at_once", "from_the_list", "while_confirming_one", "while_changing"])
async def test_cancelling_both_line_bookings_is_one_question(start):
    """2件とも取り消す確認は1回（Q04）。どこから言われても、はい1回で2件とも取り消す。"""
    async with clinic() as (sessions, ids):
        first, second = sorted((_day(5), _day(8)))
        uid, patient_id = await _patient(sessions)
        one = await _book(sessions, patient_id, ids["tokita"], first, "10:00")
        two = await _book(sessions, patient_id, ids["ueda"], second, "15:00")
        async with sessions() as db:
            await db.execute(update(Reservation).where(Reservation.id == two).values(hotpepper_synced=True))
            await db.commit()
        if start == "from_the_list":
            await send(sessions, uid, "予約をキャンセルしたいです", _wish("cancel"))
            asked = await send(sessions, uid, "両方です", _wish("cancel"))
        elif start == "while_confirming_one":
            await tap(sessions, uid, f"action=cancel_select&reservation_id={one}")
            asked = await send(sessions, uid, "両方キャンセルでお願いします", _wish("cancel"))
        elif start == "while_changing":
            await tap(sessions, uid, f"action=change_select&reservation_id={one}")
            asked = await send(sessions, uid, "やっぱり両方キャンセルしてください", _wish("cancel"))
        else:
            asked = await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        middle = [(await _reservation(sessions, rid)).status for rid in (one, two)]
        yes = next(b["data"] for b in _buttons(asked) if b.get("label") == "はい")
        done = await tap(sessions, uid, yes)
        after = [(await _reservation(sessions, rid)).status for rid in (one, two)]
        cancelled = sorted(n.reservation_id for n in await _notices(sessions, "reservation_cancelled"))
        released = [n.reservation_id for n in await _notices(sessions, "hotpepper_release_slot")]
        await _assert_nothing_pending(sessions, uid)
    stamps = [_at(first, "10:00").strftime("%Y/%m/%d %H:%M"), _at(second, "15:00").strftime("%Y/%m/%d %H:%M")]
    text, told = _text(asked), _text(done)
    assert middle == ["CONFIRMED", "CONFIRMED"], text
    assert all(stamp in text for stamp in stamps) and text.count("よろしいですか") == 1, text
    assert after == ["CANCELLED", "CANCELLED"], told
    assert _when(first) in told and _when(second, "15:00") in told and "よろしいですか" not in told, told
    assert cancelled == sorted([one, two]) and released == [two]
    assert GUIDE not in text + told


@pytest.mark.asyncio
async def test_no_to_cancelling_both_keeps_both():
    async with clinic() as (sessions, ids):
        first, second = sorted((_day(5), _day(8)))
        uid, patient_id = await _patient(sessions)
        one = await _book(sessions, patient_id, ids["tokita"], first, "10:00")
        two = await _book(sessions, patient_id, ids["ueda"], second, "15:00")
        asked = await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        no = next(b["data"] for b in _buttons(asked) if b.get("label") == "いいえ")
        sent = await tap(sessions, uid, no)
        assert [(await _reservation(sessions, rid)).status for rid in (one, two)] == ["CONFIRMED"] * 2
        await _assert_nothing_pending(sessions, uid)
    assert "残って" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_cancelling_all_with_only_hotpepper_bookings_just_guides():
    async with clinic() as (sessions, ids):
        first, second = sorted((_day(5), _day(8)))
        uid, patient_id = await _patient(sessions)
        own = [
            await _hp(sessions, patient_id, ids["tokita"], first),
            await _hp(sessions, patient_id, ids["tokita"], second, "16:00", how="linked"),
        ]
        sent = await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        assert [(await _reservation(sessions, rid)).status for rid in own] == ["CONFIRMED"] * 2
        await _assert_nothing_pending(sessions, uid)
    _assert_guided(sent, _when(first), _when(second, "16:00"))
    assert "よろしいですか" not in _text(sent)


@pytest.mark.asyncio
async def test_three_bookings_two_from_line():
    async with clinic() as (sessions, ids):
        days = sorted({_day(4), _day(6), _day(9)})
        assert len(days) == 3
        uid, patient_id = await _patient(sessions)
        one = await _book(sessions, patient_id, ids["tokita"], days[0], "10:00")
        hp = await _hp(sessions, patient_id, ids["tokita"], days[1], "11:00", how="linked")
        two = await _book(sessions, patient_id, ids["ueda"], days[2], "15:00")
        asked = await send(sessions, uid, "予約を全部キャンセルしたいです", _wish("cancel"))
        done = await send(sessions, uid, "はい、お願いします", YES)
        after = [(await _reservation(sessions, rid)).status for rid in (one, hp, two)]
    _assert_guided(asked, _when(days[1], "11:00"))
    assert after == ["CANCELLED", "CONFIRMED", "CANCELLED"], _text(done)


@pytest.mark.asyncio
async def test_one_of_both_linked_after_the_question_is_asked_again_for_the_rest():
    """2件の確認を出したあとに1件が紐づいた。見せた確認と中身が変わったので、残りだけで確認し直す（B1）。"""
    async with clinic() as (sessions, ids):
        first, second = sorted((_day(5), _day(8)))
        uid, patient_id = await _patient(sessions)
        one = await _book(sessions, patient_id, ids["tokita"], first, "10:00")
        two = await _book(sessions, patient_id, ids["ueda"], second, "15:00")
        await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        await _link(sessions, one, "linked")
        again = await send(sessions, uid, "はい", YES)
        middle = [(await _reservation(sessions, rid)).status for rid in (one, two)]
        await send(sessions, uid, "はい", YES)
        after = [(await _reservation(sessions, rid)).status for rid in (one, two)]
    _assert_guided(again, _when(first))
    assert "よろしいですか" in _text(again)
    assert middle == ["CONFIRMED", "CONFIRMED"] and after == ["CONFIRMED", "CANCELLED"]


# ─── 取消 ⇄ 変更の乗り換え・確定の直後 ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse",
    [
        ("{d}の予約を変更したいです", {"intent": "change"}),
        ("キャンセルじゃなくて、{d}の10時の予約を変更したいです", {"intent": "change", "time": "10:00"}),
    ],
)
async def test_turning_from_a_cancel_to_changing_the_hotpepper_booking(words, parse):
    async with clinic() as (sessions, ids):
        uid, _patient_id, first, _second, own_hp, own_line = await _mixed(sessions, ids)
        await tap(sessions, uid, f"action=cancel_select&reservation_id={own_line}")
        sent = await send(sessions, uid, words.format(d=_said(first)), {**parse, "date": first.isoformat()})
        await _assert_nothing_pending(sessions, uid)
        assert [(await _reservation(sessions, rid)).status for rid in (own_hp, own_line)] == ["CONFIRMED"] * 2
    text = _assert_guided(sent, _when(first))
    assert "よろしいですか" not in text, text


@pytest.mark.asyncio
async def test_turning_from_a_change_to_cancelling_the_hotpepper_booking():
    async with clinic() as (sessions, ids):
        uid, _patient_id, first, _second, own_hp, own_line = await _mixed(sessions, ids)
        await tap(sessions, uid, f"action=change_select&reservation_id={own_line}")
        sent = await send(
            sessions, uid, f"やっぱり{_said(first)}の10時の予約をキャンセルしたいです", _wish("cancel", first, "10:00")
        )
        await _assert_nothing_pending(sessions, uid)
        assert [(await _reservation(sessions, rid)).status for rid in (own_hp, own_line)] == ["CONFIRMED"] * 2
    _assert_guided(sent, _when(first))


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["change", "cancel"])
async def test_right_after_booking_the_new_booking_can_still_be_changed(what):
    """LINE で取ったばかりの予約（source_ref は「line:」）は、ホットペッパーの予約と取り違えない。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        day = _day()
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        async with sessions() as db:
            await db.execute(update(Reservation).where(Reservation.id == own).values(source_ref="line:01HXABC"))
            await db.commit()
        sent = await send(sessions, uid, {"change": "やっぱり変更", "cancel": "やっぱりキャンセル"}[what], _wish(what))
        state = await _state(sessions, uid)
    assert GUIDE not in _text(sent)
    assert state["mode"] in line._CHANGE_MODES | line._CANCEL_MODES, state


# ─── CD63・I4・I6・Q31：遅刻・どちらか分からない連絡・早く着く連絡 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["10分遅れます", "すみません、10分ほど遅刻します", "電車が遅れていて、15分くらい遅れそうです"])
async def test_a_late_notice_with_only_a_hotpepper_booking(words):
    async with clinic() as (sessions, ids):
        day = _day(1)
        uid, patient_id = await _patient(sessions)
        own = await _hp(sessions, patient_id, ids["tokita"], day)
        before = await _facts(sessions, own)
        sent = await send(sessions, uid, words, _wish("other", needs_human=True))
        await _assert_nothing_pending(sessions, uid)
        after_that = await send(sessions, uid, "やっぱり30分後ろにずらしてもらえますか？", _wish("change"))
        assert await _facts(sessions, own) == before
        await _assert_nothing_pending(sessions, uid)
    text = _text(sent)
    assert "施術時間が短くなる" in text and "このチャット" not in text, text
    assert "ホットペッパー" in text and "お電話" in text, text
    _assert_guided(after_that, _when(day))


@pytest.mark.asyncio
async def test_a_late_notice_with_a_line_booking_too_is_answered_as_before():
    async with clinic() as (sessions, ids):
        uid, *_rest = await _mixed(sessions, ids)
        sent = await send(sessions, uid, "10分遅れます", _wish("other", needs_human=True))
    assert "このチャット" in _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse",
    [
        ("30分早めに行きます", {"intent": "new", "duration_minutes": 30}),
        ("行けるか分からないです", {"intent": "other", "attendance": "unsure"}),
        ("行けないかもしれません", {"intent": "other", "attendance": "unsure_absent"}),
        ("相談したいことがあります", {"intent": "other", "needs_human": True, "has_reservation_intent": False}),
    ],
)
async def test_unclear_messages_do_not_offer_changes_in_this_chat(words, parse):
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _hp(sessions, patient_id, ids["tokita"], _day(1))
        before = await _facts(sessions, own)
        sent = await send(sessions, uid, words, parse)
        assert await _facts(sessions, own) == before
        await _assert_nothing_pending(sessions, uid)
    text = _text(sent)
    assert text and "このチャット" not in text and "変更をご希望ですか" not in text, text
    assert "ホットペッパー" in text and "電話" in text, text


# ─── (6)：問い合わせ・新しい予約は止めない ───


@pytest.mark.asyncio
async def test_asking_about_the_hotpepper_booking_is_answered():
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        await _hp(sessions, patient_id, ids["tokita"], day)
        sent = await send(sessions, uid, "予約いつだっけ？", _wish("question", has_reservation_intent=False))
    text = _text(sent)
    assert "10:00" in text and GUIDE not in text, text


@pytest.mark.asyncio
async def test_a_new_booking_is_not_stopped_by_a_hotpepper_booking():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        day, other = _day(5), _day(6)
        uid, patient_id = await _patient(sessions)
        await _hp(sessions, patient_id, ids["tokita"], day)
        sent = await send(sessions, uid, f"{_said(other)}の15時に予約したいです", _wish("new", other, "15:00"))
        state = await _state(sessions, uid)
    assert GUIDE not in _text(sent)
    assert state["mode"] in line._NEW_BOOKING_MODES, (state, _text(sent))


@pytest.mark.asyncio
async def test_wanting_the_time_of_ones_own_hotpepper_booking_does_not_offer_to_change_it():
    """自分の予約と重なる時間を頼まれたとき（CD58）、ホットペッパーの予約なら「変更でしたら…」を添えない。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        day = _day()
        uid, patient_id = await _patient(sessions)
        await _hp(sessions, patient_id, ids["tokita"], day)
        sent = await send(sessions, uid, f"{_said(day)}の10時に予約したいです", _wish("new", day, "10:00", duration_minutes=60))
    assert line._OWN_BOOKING_CHANGE_GUIDE not in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_the_guidance_falls_back_to_the_fixed_words_when_the_wording_drops_them():
    """言い回しで予約の日時や案内先が落ちたら、骨格の文で送る。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        await _hp(sessions, patient_id, ids["tokita"], day)
        async with sessions() as db:
            assert await db.scalar(select(Practitioner.id).limit(1))

        async def loose(plan):
            broken = "変更はできません。お電話ください。"
            return plan.render() if plan.rejects(broken) else broken

        with patch("app.api.line.compose_from_plan", new=loose):
            sent = await send(sessions, uid, "予約を変更したいです", _wish("change"))
    _assert_guided(sent, _when(day))
