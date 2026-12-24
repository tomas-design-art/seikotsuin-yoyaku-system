"""LINE自動予約：今ある予約のまわりの返事（旅 J84・J92・J67）。

決めごと（docs/line-autopilot/01_正解の一覧.md・03_場面と言い方の正誤表.md）：
  - Q09（J84）：予約が1件も無い人の「キャンセルしたい」「変更したい」「担当を変えたい」「半分に」は、予約が見つからないことと
    医院への電話を伝えて終える。新しい予約を作っている途中は電話にせず、下書きの言い直し／取りやめとして受ける
  - Q01・Q04・X1・F3・G1（J92）：取消の途中の「やっぱり日時を変更したい」は変更の入口へ。変更の途中の「やっぱりキャンセルで」は
    今変更している予約の取消の確認へ。古いボタンがあとから押されても、別の予約は動かない（Q35）
  - CD15・Q05・Q06・Q08（J67）：手続きをやめたら、今ある予約が残っていること（予約がある人）／またご連絡いただく旨（0件の人）
  - Q31・I4・CD11：遅刻の連絡で予約が2件以上のとき、どの予約かは聞かない。「14時半には着きます」は変更にしない

返事の事実は、Gemini の言い回しで落ちても必ず届くこと。下の fixture は、骨格の検査が許すかぎり事実を落とした言い回し
（「承知いたしました。」だけ）を返す。骨格に戻る仕組みに入っていない返事は、ここで落ちる。
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.api import line
from app.services import line_composer
from app.services.reply_plan import ReplyPlan
from tests.test_line_change_cancel_real_db import (
    TOKITA,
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

OTHER = {"intent": "other", "has_reservation_intent": False}
CANCEL = {"intent": "cancel"}
CHANGE = {"intent": "change"}

NOT_FOUND = "見つかりませんでした"
CALL_US = "医院に直接お電話ください"
STILL = "残って"
ASK_CANCEL = "「キャンセル」とお知らせください"
CONTACT_AGAIN = "またご連絡ください"


@pytest.fixture(autouse=True)
def careless_wording():
    """事実を落とした言い回しを返す Gemini の代わり。骨格の検査（rejects）が止めたときだけ骨格に戻る。"""

    async def fake(plan: ReplyPlan) -> str:
        careless = "承知いたしました。"
        return careless if plan.rejects(careless) is None else plan.render()

    with patch("app.api.line.compose_from_plan", new=fake):
        yield


def _control(action: str):
    """会話をやめるかの読み取り（Gemini）の答えを固定する。"""
    return patch(
        "app.api.line.classify_conversation_control",
        new=AsyncMock(return_value={"action": action, "confidence": "high"}),
    )


def _text(sent: list[dict]) -> str:
    return "\n".join(str(message.get("text") or "") for message in sent)


def _stamp(day, hhmm: str) -> str:
    return f"{day:%Y/%m/%d} {hhmm}"


def _data(sent: list[dict]) -> list[str]:
    return [str(button.get("data") or "") for button in _buttons(sent)]


async def _count(sessions) -> int:
    from sqlalchemy import func, select

    from app.models.reservation import Reservation

    async with sessions() as db:
        return int(await db.scalar(select(func.count(Reservation.id))))


def _unchanged(before, after) -> bool:
    return (before.status, before.start_time, before.end_time, before.practitioner_id) == (
        after.status, after.start_time, after.end_time, after.practitioner_id,
    )


async def _two(sessions, ids):
    """予約が2件ある人。1件目は 10:00、2件目は次の日の 11:00。"""
    uid, patient_id = await _patient(sessions)
    first_day, second_day = _day(5), _day(6)
    if second_day == first_day:
        second_day = _day(8)
    first = await _book(sessions, patient_id, ids["tokita"], first_day, "10:00")
    second = await _book(sessions, patient_id, ids["tokita"], second_day, "11:00")
    return uid, (first, first_day), (second, second_day)


# ─── (1) 予約が1件も無い人（Q09・旅 J84） ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        ("キャンセルしたいです", CANCEL),
        ("予約を変更したいです", CHANGE),
        ("変更したい", CHANGE),
        ("担当を変えたいです", CHANGE),
        ("予約の時間を遅くしたいです", CHANGE),
        # AI が新しい予約と読んでも、同じ返事
        ("予約の時間を遅くしたいです", {"intent": "new"}),
        ("半分にしてほしいです", {"intent": "new"}),
        ("30分遅らせたいです", {"intent": "new"}),
        ("時間を早めたいです", {"intent": "new"}),
    ],
)
async def test_without_any_reservation_the_request_ends_with_not_found_and_the_phone(text, parse):
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        replies = [await send(sessions, uid, text, parse) for _ in range(2)]
        state = await _state(sessions, uid)
        count = await _count(sessions)

    # 続けて言われても同じ返事（分からない返事として数えない）
    for sent in replies:
        assert NOT_FOUND in _text(sent) and CALL_US in _text(sent), _text(sent)
        assert not _buttons(sent), sent
    assert state["mode"] in (None, "idle") and not state["draft"], state
    assert count == 0


@pytest.mark.asyncio
async def test_without_any_reservation_a_late_notice_only_gets_the_phone():
    """遅刻の連絡でも、予約が無い人には電話の案内だけ（正解 I4）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        sent = await send(sessions, uid, "10分ほど遅れそうです", CHANGE)
        state = await _state(sessions, uid)

    assert CALL_US in _text(sent) and "チャットで承れます" not in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        ("予約したいです", {"intent": "new"}),
        ("30分でお願いします", {"intent": "new", "duration_minutes": 30}),
        ("早めでお願いします", {"intent": "new"}),
        ("仕事で遅くなるので夜がいいです", {"intent": "new", "constraints": ["time:evening"]}),
    ],
)
async def test_without_any_reservation_a_new_booking_is_not_mistaken_for_a_change(text, parse):
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        sent = await send(sessions, uid, text, parse)

    assert sent and NOT_FOUND not in _text(sent) and CALL_US not in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["予約/変更", "予約"])
async def test_without_any_reservation_the_rich_menu_continues_a_new_booking(label):
    """リッチメニューの『予約/変更』は新しい予約を続ける（Q09）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        sent = await send(sessions, uid, label)

    assert sent and NOT_FOUND not in _text(sent) and CALL_US not in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_without_any_reservation_the_change_button_says_not_found():
    """古い［予約を変更する］が、予約が無くなったあとに押された。新しい予約を始めない（Claude Code が決めたこと）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        sent = await tap(sessions, uid, "action=entry&choice=change")
        state = await _state(sessions, uid)

    assert NOT_FOUND in _text(sent) and CALL_US in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state


def _new_draft(day) -> dict:
    return {
        "date": day.isoformat(), "time": "15:00", "duration_minutes": 60, "stated_duration_minutes": 60,
        "customer_name": "記録 太郎",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["waiting_menu", "waiting_datetime", "autopilot_booking_confirm"])
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        ("変更したいです", CHANGE),
        ("担当を変えたいです", CHANGE),
        ("予約の時間を遅くしたいです", CHANGE),
        ("時間を早めたいです", CHANGE),
    ],
)
async def test_midway_a_change_without_reservation_restates_the_draft_and_never_sends_to_the_phone(mode, text, parse):
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        day = _day(9)
        await _set_state(sessions, uid, mode, _new_draft(day))
        sent = await send(sessions, uid, text, parse)
        state = await _state(sessions, uid)

    assert sent, "返事が無い"
    for word in (NOT_FOUND, "お電話", "最初から"):
        assert word not in _text(sent), _text(sent)
    assert state["mode"] == mode, state["mode"]
    assert state["draft"].get("date") == day.isoformat() and state["draft"].get("time") == "15:00", state["draft"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "parse"), [("予約をキャンセルしたいです", CANCEL), ("予約を変更したいです", CHANGE)])
async def test_midway_naming_a_reservation_that_does_not_exist_gets_not_found_and_the_phone(text, parse):
    """新しい予約の途中でも、すでにある予約を名指しした文（「◯日の予約を」）は電話（Q09）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        day, named = _day(9), _day(3)
        await _set_state(sessions, uid, "waiting_menu", _new_draft(day))
        sent = await send(
            sessions, uid, f"{named.month}/{named.day}の{text}", {**parse, "date": named.isoformat()}
        )
        state = await _state(sessions, uid)

    assert NOT_FOUND in _text(sent) and CALL_US in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state


@pytest.mark.asyncio
async def test_midway_restating_the_day_with_the_word_reservation_is_not_naming():
    """「12/20の予約で変更お願いします」は、今作っている予約の日の言い直し。無い予約の名指しと読んで電話にしない（Q09・Q41）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        await _set_state(sessions, uid, "waiting_menu", _new_draft(_day(9)))
        other = _day(12)
        sent = await send(
            sessions, uid, f"{other.month}/{other.day}の予約で変更お願いします", {**CHANGE, "date": other.isoformat()}
        )
        draft = (await _state(sessions, uid))["draft"]

    assert CALL_US not in _text(sent), _text(sent)
    assert draft.get("date") == other.isoformat(), draft


@pytest.mark.asyncio
async def test_midway_naming_the_day_of_the_draft_means_the_draft():
    """名指しした日が、今作っている予約の日なら、その下書きの取りやめ（Claude Code が決めたこと）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        day = _day(9)
        await _set_state(sessions, uid, "waiting_menu", _new_draft(day))
        sent = await send(
            sessions, uid, f"{day.month}/{day.day}の予約をキャンセルしたいです", {**CANCEL, "date": day.isoformat()}
        )
        state = await _state(sessions, uid)

    assert "お電話" not in _text(sent) and CONTACT_AGAIN in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state


# ─── (2) 取消の途中から変更へ・変更の途中から取消へ（旅 J92） ───


@pytest.mark.asyncio
async def test_journey_92_cancel_to_change_to_cancel_only_touches_the_chosen_reservation():
    async with clinic() as (sessions, ids):
        uid, (first, first_day), (second, _second_day) = await _two(sessions, ids)
        before = await _reservation(sessions, second)

        await send(sessions, uid, "キャンセルしたい", CANCEL)
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_select"

        listed = await send(sessions, uid, "やっぱり日時を変更したいです", CHANGE)
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_select"
        assert "変更するご予約" in _text(listed), _text(listed)
        assert _data(listed) == [f"action=change_select&reservation_id={rid}" for rid in (first, second)]

        await send(
            sessions, uid, f"{first_day.month}/{first_day.day}の予約でお願いします",
            {"intent": "new", "date": first_day.isoformat()},
        )
        state = await _state(sessions, uid)
        assert state["mode"] == "autopilot_change_datetime"
        assert state["draft"]["autopilot_change_reservation_id"] == first
        assert not state["draft"].get("autopilot_cancel_candidate_ids"), state["draft"]

        wished = _day(9)
        await send(
            sessions, uid, f"{wished.month}/{wished.day}の15時にしたいです",
            {**CHANGE, "date": wished.isoformat(), "time": "15:00"},
        )
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm"

        asked = await send(sessions, uid, "やっぱりキャンセルで", CANCEL)
        state = await _state(sessions, uid)
        assert state["mode"] == "autopilot_cancel_confirm"
        assert state["draft"]["autopilot_cancel_reservation_id"] == first
        assert _stamp(first_day, "10:00") in _text(asked), _text(asked)

        yes = next(data for data in _data(asked) if "yes" in data or "answer=1" in data or "value=yes" in data)
        await tap(sessions, uid, yes)
        cancelled, kept = await _reservation(sessions, first), await _reservation(sessions, second)

    assert cancelled.status == "CANCELLED"
    assert _unchanged(before, kept)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["やっぱり日時を変更したいです", "取消ではなくて、ずらしたいです", "担当を変えたいです"])
async def test_change_words_during_the_cancel_confirmation_start_the_change_of_that_reservation(text):
    """1件の人。確認の最中なら、確認していた予約の変更の聞き取りへ。予約は消えない・動かない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day = _day()
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        before = await _reservation(sessions, own)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_confirm"
        sent = await send(sessions, uid, text, CHANGE)
        state = await _state(sessions, uid)
        after = await _reservation(sessions, own)

    assert _unchanged(before, after)
    assert state["mode"] == "autopilot_change_datetime", (state["mode"], _text(sent))
    assert state["draft"]["autopilot_change_reservation_id"] == own
    assert not state["draft"].get("autopilot_cancel_reservation_id"), state["draft"]
    assert _stamp(day, "10:00")[5:10].replace("/", "") and "キャンセルして" not in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["の15時にしたいです", "の15時なら行けます"])
async def test_another_date_during_the_cancel_confirmation_becomes_a_change_confirmation(words):
    """対象と合わない日時は新しい希望（Q01）。予約は消さずに、変更の確認へ。変更の言葉が無くても同じ。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day, wished = _day(5), _day(9)
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        before = await _reservation(sessions, own)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        sent = await send(
            sessions, uid, f"やっぱり{wished.month}/{wished.day}{words}",
            {"intent": "new", "date": wished.isoformat(), "time": "15:00"},
        )
        state = await _state(sessions, uid)
        after = await _reservation(sessions, own)

    assert _unchanged(before, after)
    assert state["mode"] == "autopilot_change_confirm", (state["mode"], _text(sent))
    assert state["draft"]["autopilot_change_reservation_id"] == own
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{wished.isoformat()}T15:00")


@pytest.mark.asyncio
async def test_two_reservations_a_dated_change_in_the_cancel_list_asks_which_and_remembers_the_date():
    """一覧の最中に、対象と合わない日時つきで変更と言われた。どの予約かを聞き、選んだら言われた日時の変更の確認（X1・Q02）。"""
    async with clinic() as (sessions, ids):
        uid, (first, _first_day), (second, _second_day) = await _two(sessions, ids)
        wished = _day(9)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        sent = await send(
            sessions, uid, f"やっぱり{wished.month}/{wished.day}の15時に変更したいです",
            {**CHANGE, "date": wished.isoformat(), "time": "15:00"},
        )
        assert "変更するご予約" in _text(sent), _text(sent)
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_select"
        await tap(sessions, uid, f"action=change_select&reservation_id={second}")
        state = await _state(sessions, uid)
        statuses = [(await _reservation(sessions, rid)).status for rid in (first, second)]

    assert state["mode"] == "autopilot_change_confirm", state
    assert state["draft"]["autopilot_change_reservation_id"] == second
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{wished.isoformat()}T15:00")
    assert statuses == ["CONFIRMED", "CONFIRMED"]


@pytest.mark.asyncio
async def test_a_hint_in_the_cancel_list_still_selects_for_cancelling():
    """一覧の最中の日時は手がかり。変更の言葉が無ければ取消を続ける（Q01・Q02）。"""
    async with clinic() as (sessions, ids):
        uid, _first, (second, second_day) = await _two(sessions, ids)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        await send(
            sessions, uid, f"{second_day.month}/{second_day.day}の11時です",
            {"intent": "new", "date": second_day.isoformat(), "time": "11:00"},
        )
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_cancel_confirm"
    assert state["draft"]["autopilot_cancel_reservation_id"] == second


@pytest.mark.asyncio
async def test_repeating_the_same_date_during_the_confirmation_shows_the_same_confirmation():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day = _day()
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        sent = await send(
            sessions, uid, f"{day.month}/{day.day}の10時の予約です",
            {"intent": "new", "date": day.isoformat(), "time": "10:00"},
        )
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_cancel_confirm"
    assert state["draft"]["autopilot_cancel_reservation_id"] == own
    assert _stamp(day, "10:00") in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_naming_the_other_reservation_during_the_confirmation_confirms_that_one():
    """確認の最中に、別の予約の日時を言って取り消したいなら、その予約の取消の確認（Q04）。"""
    async with clinic() as (sessions, ids):
        uid, (first, _first_day), (second, second_day) = await _two(sessions, ids)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        await tap(sessions, uid, f"action=cancel_select&reservation_id={first}")
        sent = await send(
            sessions, uid, f"{second_day.month}/{second_day.day}の予約をキャンセルしたいです",
            {**CANCEL, "date": second_day.isoformat()},
        )
        state = await _state(sessions, uid)
        statuses = [(await _reservation(sessions, rid)).status for rid in (first, second)]

    assert state["mode"] == "autopilot_cancel_confirm"
    assert state["draft"]["autopilot_cancel_reservation_id"] == second, _text(sent)
    assert _stamp(second_day, "11:00") in _text(sent), _text(sent)
    assert statuses == ["CONFIRMED", "CONFIRMED"]


@pytest.mark.asyncio
async def test_a_new_booking_wish_during_the_cancel_confirmation_leaves_the_reservation():
    """「予約したいです」なら取消をやめて新しい予約（Q01）。今ある予約は変えない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(), "10:00")
        before = await _reservation(sessions, own)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        sent = await send(sessions, uid, "やっぱり新しく予約したいです", {"intent": "new"})
        state = await _state(sessions, uid)
        after = await _reservation(sessions, own)

    assert _unchanged(before, after)
    assert sent and "キャンセルして" not in _text(sent), _text(sent)
    assert not str(state["mode"] or "").startswith(("autopilot_cancel", "autopilot_change")), state["mode"]
    assert not state["draft"].get("autopilot_cancel_reservation_id"), state["draft"]


@pytest.mark.asyncio
async def test_cancelling_another_reservation_from_the_change_names_that_one():
    """変更の途中で、別の予約の日時を言って取り消したいなら、その予約の取消の確認（Q04）。"""
    async with clinic() as (sessions, ids):
        uid, (first, _first_day), (second, second_day) = await _two(sessions, ids)
        await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": first})
        sent = await send(
            sessions, uid, f"{second_day.month}/{second_day.day}の予約をキャンセルしたいです",
            {**CANCEL, "date": second_day.isoformat()},
        )
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_cancel_confirm"
    assert state["draft"]["autopilot_cancel_reservation_id"] == second, _text(sent)


@pytest.mark.asyncio
async def test_old_buttons_never_move_another_reservation():
    """取消から変更へ移ったあとに、古い取消の確認の［はい］が押されても、何も実行しない（Q35）。"""
    async with clinic() as (sessions, ids):
        uid, (first, _first_day), (second, _second_day) = await _two(sessions, ids)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        asked = await tap(sessions, uid, f"action=cancel_select&reservation_id={first}")
        old_yes = _data(asked)[0]
        await send(sessions, uid, "やっぱり日時を変更したいです", CHANGE)
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_datetime"
        await tap(sessions, uid, old_yes)
        # 今度は2件目の取消の確認を出してから、1件目の古い［はい］
        await _set_state(sessions, uid, "idle", {})
        await tap(sessions, uid, f"action=cancel_select&reservation_id={second}")
        await tap(sessions, uid, old_yes)
        statuses = [(await _reservation(sessions, rid)).status for rid in (first, second)]

    assert statuses == ["CONFIRMED", "CONFIRMED"]


# ─── (3) 手続きをやめたときの一言（旅 J67） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("by_button", [True, False])
async def test_no_to_the_cancel_confirmation_says_the_reservation_stays(by_button):
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day = _day()
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        asked = await send(sessions, uid, "キャンセルしたいです", CANCEL)
        if by_button:
            sent = await tap(sessions, uid, _data(asked)[1])
        else:
            sent = await send(sessions, uid, "いいえ", {**OTHER, "polarity": "negative"})
        state = await _state(sessions, uid)
        status = (await _reservation(sessions, own)).status
        # いいえ のあとの「やっぱりキャンセルします」は、もう一度確認を出してから（J67）
        again = await send(sessions, uid, "やっぱりキャンセルします", CANCEL)
        still = (await _reservation(sessions, own)).status

    assert STILL in _text(sent) and _stamp(day, "10:00") in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state
    assert status == still == "CONFIRMED"
    assert "よろしい" in _text(again), _text(again)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["autopilot_cancel_select", "autopilot_change_select"])
@pytest.mark.parametrize("text", ["いいえ", "どれでもないです", "やっぱりやめます"])
async def test_declining_the_list_stops_and_says_both_reservations_stay(mode, text):
    """予約を選ぶ一覧の最中の「いいえ」「どれでもない」「やっぱりやめます」は、手続きをやめる（Q06・IN31）。"""
    async with clinic() as (sessions, ids):
        uid, (first, first_day), (second, second_day) = await _two(sessions, ids)
        await _set_state(sessions, uid, mode, {
            "autopilot_cancel_candidate_ids": [first, second], "autopilot_change_candidate_ids": [first, second],
        })
        sent = await send(sessions, uid, text, {**OTHER, "polarity": "negative"})
        state = await _state(sessions, uid)

    assert STILL in _text(sent), _text(sent)
    assert _stamp(first_day, "10:00") in _text(sent) and _stamp(second_day, "11:00") in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["abandon_booking", "continue"])
async def test_stopping_the_change_says_the_reservation_stays(control):
    """変更の途中の「やっぱりやめます」。会話をやめるかの読み取り（Gemini）がどう答えても同じ（Q06）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day = _day()
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        with _control(control):
            sent = await send(sessions, uid, "やっぱりやめます", {**OTHER, "polarity": "negative"})
        state = await _state(sessions, uid)

    assert STILL in _text(sent) and _stamp(day, "10:00") in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state


@pytest.mark.asyncio
async def test_an_unclear_postponement_during_the_cancel_confirmation_shows_the_confirmation_again():
    """取消の確認の最中の「また今度で」は、取消をやめたと決めず同じ確認を出し直す（Q06）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day = _day()
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        with _control("abandon_booking"):
            sent = await send(sessions, uid, "また今度で", OTHER)
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_cancel_confirm"
    assert state["draft"]["autopilot_cancel_reservation_id"] == own
    assert _stamp(day, "10:00") in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("booked", [True, False])
@pytest.mark.parametrize(
    ("text", "parse"),
    [("行けなくなりました", CANCEL), ("やっぱりやめます", OTHER), ("また連絡します", OTHER)],
)
async def test_stopping_a_new_booking_tells_what_remains(booked, text, parse):
    """新しい予約の途中。予約がある人には残っていることと取り消し方、0件の人にはまたご連絡いただく旨（Q05・Q08）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day = _day(3)
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00") if booked else None
        await _set_state(sessions, uid, "waiting_menu", _new_draft(_day(9)))
        with _control("continue" if parse is CANCEL else "abandon_booking"):
            sent = await send(sessions, uid, text, parse)
        state = await _state(sessions, uid)
        status = (await _reservation(sessions, own)).status if own else None

    if booked:
        assert STILL in _text(sent) and _stamp(day, "10:00") in _text(sent) and ASK_CANCEL in _text(sent), _text(sent)
        assert status == "CONFIRMED"
    else:
        assert CONTACT_AGAIN in _text(sent) and STILL not in _text(sent), _text(sent)
    assert "お電話" not in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state


@pytest.mark.asyncio
@pytest.mark.parametrize("booked", [True, False])
@pytest.mark.parametrize("text", ["また連絡します", "明日また連絡します", "やっぱりやめます", "やっぱりやめておきます。"])
@pytest.mark.parametrize("parse", [OTHER, CANCEL])
async def test_stop_words_with_nothing_in_progress(booked, text, parse):
    """何も進んでいない場面（Q08）。AI が取消と読んでも、取消の確認は出さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day = _day(3)
        if booked:
            await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        sent = await send(sessions, uid, text, parse)
        state = await _state(sessions, uid)

    if booked:
        assert STILL in _text(sent) and _stamp(day, "10:00") in _text(sent) and ASK_CANCEL in _text(sent), _text(sent)
    else:
        assert CONTACT_AGAIN in _text(sent) and NOT_FOUND not in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["また連絡します", "やっぱりやめます"])
async def test_stop_words_during_the_identity_check(text):
    """本人確認の最中（Q08）。文を氏名と読まず、下書きを捨てて、承知とまたご連絡いただく旨で終える。"""
    async with clinic() as (sessions, _ids):
        uid = "U-setup-stop"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {"setup_phone": "090-0000-0000"})
        sent = await send(sessions, uid, text, OTHER)
        state = await _state(sessions, uid)

    assert CONTACT_AGAIN in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle") and not state["draft"], state


@pytest.mark.asyncio
async def test_the_wording_model_cannot_drop_the_facts():
    """Gemini が「残っていること」を落としたら、骨格をそのまま送る（本物の compose_from_plan で）。"""
    plan = line._procedure_stopped_plan([], lead="承知いたしました。")
    answer = {"candidates": [{"content": {"parts": [{"text": "承知いたしました。"}]}}]}

    class Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return answer

    with patch("app.config.settings.gemini_api_key", "test-key"), patch(
        "httpx.AsyncClient.post", new=AsyncMock(return_value=Response())
    ):
        assert await line_composer.compose_from_plan(plan) == plan.render()
    assert CONTACT_AGAIN in plan.render()


# ─── (4) 遅刻の連絡（Q31・I4・CD11） ───


def _is_late_reply(text: str) -> bool:
    return "短くなる" in text and "チャットで承れます" in text and "どのご予約" not in text and "ご希望の日時を" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["10分ほど遅れそうです", "14時半には着きます", "15時過ぎになりそうです"])
async def test_two_reservations_a_late_notice_does_not_ask_which(text):
    async with clinic() as (sessions, ids):
        uid, (first, _d1), (second, _d2) = await _two(sessions, ids)
        parse = {**CHANGE, "time": "14:30"} if "14" in text else {**CHANGE, "time": "15:00"} if "15" in text else CHANGE
        before = [await _reservation(sessions, rid) for rid in (first, second)]
        sent = await send(sessions, uid, text, parse)
        state = await _state(sessions, uid)
        after = [await _reservation(sessions, rid) for rid in (first, second)]

    assert _is_late_reply(_text(sent)), _text(sent)
    assert not _buttons(sent), sent
    assert state["mode"] in (None, "idle") and not state["draft"], state
    assert all(_unchanged(b, a) for b, a in zip(before, after))


@pytest.mark.asyncio
@pytest.mark.parametrize("two", [True, False])
@pytest.mark.parametrize("text", ["14時半には着きます", "14時半過ぎになりそうです"])
async def test_an_arrival_time_after_the_late_reply_is_not_a_change(two, text):
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day = _day()
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        if two:
            await _book(sessions, patient_id, ids["tokita"], _day(8), "11:00")
        before = await _reservation(sessions, own)
        await send(sessions, uid, "少し遅れそうです", CHANGE)
        sent = await send(sessions, uid, text, {**CHANGE, "time": "14:30"})
        state = await _state(sessions, uid)
        after = await _reservation(sessions, own)

    assert _is_late_reply(_text(sent)), _text(sent)
    assert state["mode"] not in ("autopilot_change_confirm", "autopilot_change_select"), state["mode"]
    assert _unchanged(before, after)


@pytest.mark.asyncio
@pytest.mark.parametrize("after_late_reply", [False, True])
@pytest.mark.parametrize(
    "text, start",
    [("30分遅らせてください。20分前に着きます", "10:30"), ("30分早めてほしいです。10分前に着きます", "09:30")],
)
async def test_a_shift_request_with_an_arrival_time_is_a_change(after_late_reply, text, start):
    """着く分数が一緒に書いてあっても、開始をずらす依頼（F9）。遅刻の連絡の返事で終わらせない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day = _day()
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        before = await _reservation(sessions, own)
        if after_late_reply:
            await send(sessions, uid, "少し遅れそうです", CHANGE)
        await send(sessions, uid, text, {**CHANGE, "duration_minutes": 30})
        state = await _state(sessions, uid)
        after = await _reservation(sessions, own)

    assert state["mode"] == "autopilot_change_confirm", state
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{day.isoformat()}T{start}")
    assert _unchanged(before, after)


@pytest.mark.asyncio
async def test_a_shift_without_an_amount_with_an_arrival_time_asks_how_long():
    """「遅らせてください。20分前に着きます」：20分は着く分数。何分ずらすかを聞く（F9）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(), "10:00")
        sent = await send(sessions, uid, "遅らせてください。20分前に着きます", CHANGE)

    assert "何分" in _text(sent), _text(sent)
    assert not _is_late_reply(_text(sent)), _text(sent)


@pytest.mark.parametrize("text", ["遅らせなくて大丈夫です。14時には着きます", "14時半には着きます", "30分遅れて14時半に着きます"])
def test_an_arrival_time_without_a_shift_request_stays_a_notice(text):
    assert line._tells_expected_arrival(text)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["15時にしてください", "15時でお願いします"])
async def test_a_clear_time_after_the_late_reply_is_a_change(text):
    """1件なら変更の確認へ（CD11）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        day = _day()
        own = await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        await send(sessions, uid, "少し遅れそうです", CHANGE)
        await send(sessions, uid, text, {"intent": "new", "time": "15:00"})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", state
    assert state["draft"]["autopilot_change_reservation_id"] == own
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{day.isoformat()}T15:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("parse", [{"intent": "new", "time": "15:00"}, {"intent": "change", "time": "15:00"}])
async def test_two_reservations_a_clear_time_after_the_late_reply_asks_which_then_confirms(parse):
    """2件以上なら、どの予約かを一覧で聞き（X1）、選んだ予約の、言われた時刻への変更の確認を出す（Q31）。"""
    async with clinic() as (sessions, ids):
        uid, (first, first_day), (second, _second_day) = await _two(sessions, ids)
        await send(sessions, uid, "少し遅れそうです", CHANGE)
        listed = await send(sessions, uid, "15時にしてください", parse)
        assert _data(listed) == [f"action=change_select&reservation_id={rid}" for rid in (first, second)], _text(listed)
        await send(sessions, uid, "1番", {"intent": "other"})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", state
    assert state["draft"]["autopilot_change_reservation_id"] == first
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{first_day.isoformat()}T15:00")


@pytest.mark.asyncio
async def test_two_reservations_a_new_booking_after_the_late_reply_is_new():
    """遅刻の案内の直後の「予約したいです」は新しい予約（IN45）。"""
    async with clinic() as (sessions, ids):
        uid, _first, _second = await _two(sessions, ids)
        wished = _day(9)
        await send(sessions, uid, "少し遅れそうです", CHANGE)
        sent = await send(
            sessions, uid, f"{wished.month}/{wished.day}の15時に予約したいです",
            {"intent": "new", "date": wished.isoformat(), "time": "15:00"},
        )
        state = await _state(sessions, uid)

    assert "変更するご予約" not in _text(sent), _text(sent)
    assert not str(state["mode"] or "").startswith("autopilot_change"), state["mode"]


# ─── つなぎ目（一覧の予約が消えた・日の言い間違い・本人確認の途中・担当） ───


async def _cancel_all(sessions, *reservation_ids: int) -> None:
    from app.models.reservation import Reservation

    async with sessions() as db:
        for reservation_id in reservation_ids:
            (await db.get(Reservation, reservation_id)).status = "CANCELLED"
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "key"),
    [("autopilot_cancel_select", "autopilot_cancel_candidate_ids"), ("autopilot_change_select", "autopilot_change_candidate_ids")],
)
@pytest.mark.parametrize("remains", [True, False])
async def test_a_list_whose_reservations_are_all_gone(mode, key, remains):
    """一覧を出したあとに、並べた予約が医院で取り消された。今ある予約で選び直し、1件も無ければ見つからないことと電話（Q09）。"""
    async with clinic() as (sessions, ids):
        uid, (first, _d1), (second, _d2) = await _two(sessions, ids)
        await _set_state(sessions, uid, mode, {key: [first, second]})
        await _cancel_all(sessions, first, second)
        day = _day(9)
        if remains:
            async with sessions() as db:
                from sqlalchemy import select

                from app.models.patient import Patient

                patient_id = await db.scalar(select(Patient.id).where(Patient.line_id == uid))
            left = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        sent = await send(sessions, uid, "1番", OTHER)
        draft = (await _state(sessions, uid))["draft"]

    if remains:
        assert "13:00" in _text(sent) and NOT_FOUND not in _text(sent), _text(sent)
        assert left in (draft.get("autopilot_cancel_reservation_id"), draft.get("autopilot_change_reservation_id"))
    else:
        assert NOT_FOUND in _text(sent) and CALL_US in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_a_destination_said_in_the_change_list_is_remembered():
    """変更する予約を選ぶ一覧の最中に言った動かす先は、捨てずに覚えておく（Q02）。"""
    async with clinic() as (sessions, ids):
        uid, (first, first_day), _second = await _two(sessions, ids)
        await send(sessions, uid, "予約を変更したいです", CHANGE)
        await send(sessions, uid, "15時にしたいです", {**CHANGE, "time": "15:00"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_select"
        await send(sessions, uid, "1番", OTHER)
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", state
    assert state["draft"]["autopilot_change_reservation_id"] == first
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{first_day.isoformat()}T15:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["の予約です", "の予約でお願いします", "のほうです"])
async def test_a_wrong_date_naming_a_reservation_is_not_a_destination(ending):
    """予約の日を言い間違えて名指しした文は、動かす先ではない。一覧を出し直し、覚えない（Q02：手がかりで絞れないとき）。"""
    async with clinic() as (sessions, ids):
        uid, (first, _d1), _second = await _two(sessions, ids)
        wrong = _day(10)
        await send(sessions, uid, "予約を変更したいです", CHANGE)
        sent = await send(sessions, uid, f"{wrong.month}/{wrong.day}{ending}", {**OTHER, "date": wrong.isoformat()})
        assert any("change_select" in data for data in _data(sent)), sent
        await send(sessions, uid, "1番", OTHER)
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_datetime", state
    assert state["draft"]["autopilot_change_reservation_id"] == first


def _listed(*starts: str):
    from datetime import datetime
    from types import SimpleNamespace

    from app.utils.datetime_jst import JST

    return [
        SimpleNamespace(id=number, start_time=datetime.fromisoformat(start).replace(tzinfo=JST))
        for number, start in enumerate(starts, 1)
    ]


@pytest.mark.parametrize("text", ["1/2の予約です", "１／２の予約です", "1月2日のほう", "2日の予約", "1時の予約です", "2時半のほうです", "1:30のやつ"])
def test_numbers_in_a_date_or_time_are_not_the_number_in_the_list(text):
    """一覧に無い日時を言った文の数字を、一覧の番号と読まない。取り違えた取消は元に戻せない（Q02：絞れなければ出し直す）。"""
    from app.api.line import _select_cancel_targets

    assert _select_cancel_targets(text, _listed("2026-12-28T10:00", "2027-01-06T15:00")) == []


@pytest.mark.parametrize(
    ("text", "parsed", "chosen"),
    [
        ("1月6日の2番です", None, 2),
        ("2番の予約です", None, 2),
        ("1番を3時に", {"time": "15:00"}, 1),  # 番号を言っていれば番号。時刻は動かす先
        ("1番を15時に", {"time": "15:00"}, 1),
        ("1番目です。3時にしてください", {"time": "15:00"}, 1),
        ("1番早くない、3時のほうです", {"time": "15:00"}, 2),  # 番号ではない「1番」
        ("28日の予約", {"date": "2026-12-28"}, 1),
        ("来週の水曜のほうです", {"date": "2027-01-06"}, 2),
    ],
)
def test_a_reservation_in_the_list_is_picked_by_number_or_by_what_was_read(text, parsed, chosen):
    from app.api.line import _select_cancel_targets

    picked = _select_cancel_targets(text, _listed("2026-12-28T10:00", "2027-01-06T15:00"), parsed)
    assert [reservation.id for reservation in picked] == [chosen]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["autopilot_cancel_select", "autopilot_cancel_confirm"])
async def test_a_wrong_date_naming_a_reservation_keeps_the_cancel_going(mode):
    """取消の途中も同じ。変更へは移らず、同じ一覧・同じ確認を出し直す（Q01・Q02）。"""
    async with clinic() as (sessions, ids):
        uid, (first, _d1), _second = await _two(sessions, ids)
        wrong = _day(10)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        if mode == "autopilot_cancel_confirm":
            await send(sessions, uid, "1番", OTHER)
        sent = await send(
            sessions, uid, f"{wrong.month}/{wrong.day}の予約でお願いします", {"intent": "new", "date": wrong.isoformat()}
        )
        state = await _state(sessions, uid)

    assert sent and state["mode"] == mode, (state["mode"], _text(sent))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "parse", "after"),
    [
        ("予約をキャンセルしたいです", CANCEL, "autopilot_cancel_confirm"),
        ("行けなくなりました", CANCEL, "autopilot_cancel_confirm"),
        ("予約を変更したいです", CHANGE, "autopilot_change_datetime"),
    ],
)
@pytest.mark.parametrize("booked", [True, False])
async def test_a_request_during_the_identity_check_is_taken_after_it(text, parse, after, booked):
    """氏名・電話の入力待ちの取消・変更の依頼（CD12・Q32）。本人の確認が要ることを伝えて入力の質問を続け、
    済んだあとに予約があれば取消の確認・変更へ、無ければ見つからないことと電話（Q09）。"""
    from app.models.patient import Patient

    phone = "09012345678"
    async with clinic() as (sessions, ids):
        async with sessions() as db:
            patient = Patient(name="見本 花子", phone=phone)
            db.add(patient)
            await db.commit()
            patient_id = patient.id
        own = await _book(sessions, patient_id, ids["tokita"], _day(), "10:00") if booked else None
        uid = "U-setup-request"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        asked = await send(sessions, uid, text, parse)
        waiting = await _state(sessions, uid)
        sent = await send(sessions, uid, f"見本 花子 {phone}", parse)
        state = await _state(sessions, uid)
        status = (await _reservation(sessions, own)).status if own else None

    assert waiting["mode"] == "autopilot_setup_name_phone"
    assert "ご本人の確認が必要" in _text(asked) and "電話番号" in _text(asked) and CALL_US not in _text(asked), _text(asked)
    if booked:
        assert state["mode"] == after and status == "CONFIRMED", (state["mode"], _text(sent))
    else:
        assert NOT_FOUND in _text(sent) and CALL_US in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("booked", [True, False])
async def test_midway_changing_the_practitioner_without_a_name_offers_the_names(booked):
    """新しい予約の途中の「担当を変えたい」は、新しい予約の担当をボタンで聞く（CD10）。すでにある予約には触れない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(3), "10:00") if booked else None
        before = await _reservation(sessions, own) if own else None
        await _set_state(sessions, uid, "waiting_menu", _new_draft(_day(9)))
        sent = await send(sessions, uid, "担当を変えたいです", CHANGE)
        kept = await _state(sessions, uid)
        buttons = _buttons(sent)
        await send(sessions, uid, str(buttons[-1].get("text")), {"intent": "new", "practitioner": buttons[-1].get("label")})
        state = await _state(sessions, uid)
        after = await _reservation(sessions, own) if own else None

    assert [button["label"] for button in buttons] == [TOKITA, UEDA], sent
    assert kept["mode"] == "waiting_menu" and kept["draft"].get("time") == "15:00", kept
    assert state["draft"].get("practitioner_id") == ids["ueda"], state["draft"]
    if own:
        assert _unchanged(before, after)
