"""LINE自動予約：合言葉なしの、全員用の入口（正解 A14・02_穴の一覧「合言葉なしの入口」）。本物の PostgreSQL で固定する。

オーナーの判断 2026-12-31：2027-01-01 から、合言葉なしで患者さん全員に公開する。
  - 予約の話を送ってきた人は、合言葉なしで本人確認から始める。そのとき言われた希望は覚えて、本人確認のあとに受ける（Q32）
  - 予約の話でなければ、つながっていない人には何もしない（A8）。スタッフが止めた人にも何もしない（A12・test_line_staff_stop_real_db.py）
  - 本人確認の途中で日付が変わった人：予約の話なら最初から、氏名・電話番号・生年月日が届けば入力として受ける。ほかは何もしない
  - 入口だけを合言葉に戻せる（LINE_AUTOPILOT_OPEN_TO_ALL=false）。全部止めるのは LINE_AUTOPILOT_ENABLED=false
受け口は /webhook から通す。
"""
from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest

from app.api import line
from app.models.line_autopilot_log import LineAutopilotLog
from app.models.line_user_state import LineUserState
from app.models.notification_log import NotificationLog
from app.models.patient import Patient
from app.models.reservation import Reservation
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import _book, _buttons, _day, _set_state, clinic
from tests.test_line_day_boundary_real_db import _age
from tests.test_line_staff_stop_real_db import (
    ALL_ROUTES, NAME, PHONE, _registered, _rows, _saved_state, deliver, event, outside_world, recording_on,
)

NAME_PHONE, READING_BIRTH, CONFIRM_NEW = (
    "autopilot_setup_name_phone", "autopilot_setup_reading_birth", "autopilot_setup_confirm_new"
)
WISH = "明日の10時に予約したいです"
_ = recording_on  # fixture


def _uid() -> str:
    return f"U-{uuid4().hex}"


def _tomorrow_at_ten() -> dict:
    return {"intent": "new", "date": _day(1).isoformat(), "time": "10:00"}


async def _says(sessions, uid: str, text: str, parse: dict | None = None, rollout: str = "autopilot"):
    return await deliver(sessions, event(uid, "text", text), rollout=rollout, parse=parse)


async def _presses(sessions, uid: str, world, label: str):
    data = next((b["data"] for b in _buttons(world.sent) if b.get("label") == label), None)
    assert data, f"「{label}」のボタンが無い: {world.text}"
    return await deliver(sessions, event(uid, "button", data), rollout="autopilot")


def _asks_who(world) -> bool:
    return "お名前" in world.text and "電話番号" in world.text


async def _nothing_left(sessions) -> None:
    for model in (LineUserState, NotificationLog, LineAutopilotLog, Patient, Reservation):
        assert await _rows(sessions, model) == [], model.__name__


# ─── 予約の話なら、合言葉なしで始まる ───


@ALL_ROUTES
@pytest.mark.asyncio
async def test_a_stranger_who_wants_to_book_is_asked_who_they_are(recording_on, rollout):
    async with clinic() as (sessions, _ids):
        recording_on(sessions)
        uid = _uid()
        world = await _says(sessions, uid, WISH, rollout=rollout)
        mode, context = await _saved_state(sessions, uid)
        records = await _rows(sessions, LineAutopilotLog)
        left = [await _rows(sessions, model) for model in (Reservation, Patient, NotificationLog)]

    assert _asks_who(world), world.text
    assert len([c for c in world.calls if c.startswith("POST")]) == 1, "返事は1回"
    assert "自動受付" in world.text and "ご希望を承りました" in world.text
    assert "はじめての方" in world.text, "登録の無い人が、何を打てばよいか分からない"
    assert "照合できません" not in world.text and "リセット" not in world.text
    assert mode == NAME_PHONE
    assert context.get("setup_wish_text") == WISH
    assert not (context.get("draft") or {}).get("setup_name"), "LINE の表示名を、打たれた氏名として覚えた"
    assert world.parsed == 0, "はじめの1通の見分けに AI を使った"
    assert records, "はじめの1通が記録に無い"
    assert left == [[], [], []]


@pytest.mark.parametrize("text", ["予約/変更", "予約したいです", "予約"])
@pytest.mark.asyncio
async def test_the_menu_button_also_starts(text):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        world = await _says(sessions, uid, text)
        mode, _context = await _saved_state(sessions, uid)

    assert _asks_who(world) and mode == NAME_PHONE, world.text


@pytest.mark.asyncio
async def test_a_newcomer_books_from_the_first_message_to_the_end():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid = _uid()
        await _says(sessions, uid, WISH)
        await _says(sessions, uid, f"見本 次郎 {PHONE}")
        await _says(sessions, uid, "みほん じろう 1985-03-15")
        assert (await _saved_state(sessions, uid))[0] == CONFIRM_NEW
        offer = await _says(sessions, uid, "はい", _tomorrow_at_ten())
        assert await _rows(sessions, Reservation) == [], "はい をもらう前に予約を作った"
        done = await _presses(sessions, uid, offer, "はい")
        (booked,) = await _rows(sessions, Reservation)
        (patient,) = await _rows(sessions, Patient)

    assert "10:00" in offer.text, offer.text
    assert patient.line_id == uid and patient.line_autopilot_enabled and patient.name.replace(" ", "") == "見本次郎"
    assert booked.start_time.astimezone(JST).strftime("%Y-%m-%d %H:%M") == f"{_day(1).isoformat()} 10:00"
    assert booked.practitioner_id == ids["tokita"] and booked.patient_id == patient.id, done.text


@pytest.mark.asyncio
async def test_a_registered_patient_who_writes_everything_at_once_goes_straight_to_the_confirmation():
    """「明日の10時に予約したいです。見本 花子 090…」：1通で本人確認まで済み、もう一度は聞かない。"""
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        patient_id = await _registered(sessions, None, enabled=False)
        uid = _uid()
        world = await _says(sessions, uid, f"明日の10時に予約したいです。\n{NAME} {PHONE}", _tomorrow_at_ten())
        (patient,) = await _rows(sessions, Patient)

    assert patient.id == patient_id and patient.line_id == uid and patient.line_autopilot_enabled
    assert "LINE連携が完了しました" in world.text and not _asks_who(world), world.text


@pytest.mark.parametrize("text", ["明日の予約をキャンセルしたいです", "明日行けなくなりました"])
@pytest.mark.asyncio
async def test_a_cancellation_from_someone_not_linked_yet_waits_for_the_identity(text):
    async with clinic() as (sessions, ids):
        patient_id = await _registered(sessions, None, enabled=False)
        await _book(sessions, patient_id, ids["tokita"], _day(1), "10:00")
        uid = _uid()
        first = await _says(sessions, uid, text)
        linked = await _says(
            sessions, uid, f"{NAME} {PHONE}", {"intent": "cancel", "date": _day(1).isoformat(), "time": None}
        )
        before_yes = (await _rows(sessions, Reservation))[0].status
        await _presses(sessions, uid, linked, "はい")
        after_yes = (await _rows(sessions, Reservation))[0].status

    assert _asks_who(first) and "ご本人の確認が必要です" in first.text, first.text
    assert "10:00" in linked.text, linked.text
    assert before_yes == "CONFIRMED" and after_yes == "CANCELLED"


@pytest.mark.parametrize("text", ["予約は入っていますか？", "私の予約はいつですか？", "予約の確認をお願いします", "次回はいつでしたっけ？"])
@pytest.mark.asyncio
async def test_asking_for_the_own_booking_is_not_answered_with_not_found_before_the_identity(text):
    """まだ誰か分からないうちに「予約が見つかりません」と言うのは、うその案内になる。確認が済んだら、その予約を答える。"""
    async with clinic() as (sessions, ids):
        patient_id = await _registered(sessions, None, enabled=False)
        await _book(sessions, patient_id, ids["tokita"], _day(3), "15:00")
        uid = _uid()
        first = await _says(sessions, uid, text)
        linked = await _says(
            sessions, uid, f"{NAME} {PHONE}",
            {"intent": "question", "has_reservation_intent": False, "question_category": "reservation_status"},
        )

    assert _asks_who(first), first.text
    assert "見つかりません" not in first.text and "お電話ください" not in first.text, first.text
    assert "15:00" in linked.text, linked.text


@pytest.mark.asyncio
async def test_a_question_about_openings_is_answered_and_then_the_identity_is_asked():
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid = _uid()
        world = await _says(sessions, uid, "明日空いてますか？")
        mode, _context = await _saved_state(sessions, uid)

    assert _asks_who(world) and mode == NAME_PHONE, world.text
    assert "お電話" not in world.text.replace("お電話番号", ""), world.text


@pytest.mark.parametrize("old_mode", ["manual", "shadow_pending_admin", "shadow_drafting", "idle"])
@pytest.mark.asyncio
async def test_someone_left_in_an_old_mode_starts_fresh(old_mode):
    """前の仕組みの状態が残っている人も、同じ入口から。前の下書きは持ち込まない。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _set_state(sessions, uid, old_mode, {"date": _day(5).isoformat(), "time": "18:00"})
        world = await _says(sessions, uid, WISH)
        mode, context = await _saved_state(sessions, uid)

    assert _asks_who(world) and mode == NAME_PHONE, world.text
    assert not context.get("draft") or "18:00" not in str(context["draft"])


@pytest.mark.asyncio
async def test_a_patient_whose_line_is_known_but_not_yet_automatic_goes_through_the_same_identity():
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid = _uid()
        patient_id = await _registered(sessions, uid, enabled=False)
        first = await _says(sessions, uid, WISH)
        linked = await _says(sessions, uid, f"{NAME} {PHONE}", _tomorrow_at_ten())
        (patient,) = await _rows(sessions, Patient)

    assert _asks_who(first), first.text
    assert patient.id == patient_id and patient.line_autopilot_enabled and patient.line_id == uid
    assert "10:00" in linked.text, linked.text


@pytest.mark.asyncio
async def test_a_second_try_after_giving_up_starts_again():
    """本人確認の途中でやめた人が、また予約の話を書けば、もう一度最初から。前の希望は残っていない。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _says(sessions, uid, WISH)
        await _says(sessions, uid, "やっぱりやめます")
        assert (await _saved_state(sessions, uid))[0] == "idle"
        thanks = await _says(sessions, uid, "ありがとうございました")
        again = await _says(sessions, uid, "木曜日の15時でお願いします")
        _mode, context = await _saved_state(sessions, uid)

    assert thanks.calls == []
    assert _asks_who(again)
    assert context.get("setup_wish_text") == "木曜日の15時でお願いします"


# ─── 予約の話でなければ、つながっていない人には何もしない（A8） ───


LEFT_TO_THE_STAFF = {
    "thanks": ("text", "ありがとうございました"),
    "parking": ("text", "駐車場はありますか？"),
    "late": ("text", "すみません、10分遅れます"),
    "coming": ("text", "今から行きます"),
    "pain": ("text", "腰が痛いです"),
    "hello": ("text", "こんにちは"),
    "image": ("image", ""),
    "sticker": ("sticker", ""),
    "follow": ("follow", ""),
    "old_button": ("button", "action=confirm&form=booking&answer=yes"),
}


@ALL_ROUTES
@pytest.mark.parametrize("way", list(LEFT_TO_THE_STAFF))
@pytest.mark.asyncio
async def test_everything_else_from_a_stranger_is_left_to_the_staff(recording_on, way, rollout):
    async with clinic() as (sessions, _ids):
        recording_on(sessions)
        world = await deliver(sessions, event(_uid(), *LEFT_TO_THE_STAFF[way]), rollout=rollout)
        await _nothing_left(sessions)

    assert world.calls == [] and world.parsed == 0


# ─── 止め方 ───


@ALL_ROUTES
@pytest.mark.asyncio
async def test_the_entry_alone_can_be_put_back_to_the_keyword(recording_on, rollout):
    async with clinic() as (sessions, _ids):
        recording_on(sessions)
        uid = _uid()
        with patch("app.api.line.settings.line_autopilot_open_to_all", False):
            silent = await _says(sessions, uid, WISH, rollout=rollout)
            await _nothing_left(sessions)
            by_keyword = await _says(sessions, uid, line.AUTOPILOT_SETUP_KEYWORD, rollout=rollout)

    assert silent.calls == [] and silent.parsed == 0
    assert _asks_who(by_keyword)


@ALL_ROUTES
@pytest.mark.asyncio
async def test_the_main_switch_stops_the_open_entry_too(recording_on, rollout):
    async with clinic() as (sessions, _ids):
        recording_on(sessions)
        async with outside_world(sessions, rollout) as world:
            from tests.test_line_staff_stop_real_db import _webhook

            with patch("app.api.line.settings.line_autopilot_enabled", False):
                await _webhook(sessions, event(_uid(), "text", WISH))
                await line.process_pending_line_events()
        await _nothing_left(sessions)

    assert world.calls == [] and world.parsed == 0


def test_the_entry_is_open_unless_it_is_turned_off():
    """オーナーの判断：設定の画面で何も足さなくても、反映すれば全員に開く。"""
    from app.config import Settings

    assert Settings.model_fields["line_autopilot_open_to_all"].default is True


# ─── 本人確認の途中で日付が変わった人 ───


async def _left_halfway(sessions, uid: str) -> None:
    await _says(sessions, uid, WISH)
    await _says(sessions, uid, "見本 次郎")
    await _age(sessions, uid)


@pytest.mark.asyncio
async def test_the_next_day_a_booking_talk_starts_from_the_beginning():
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _left_halfway(sessions, uid)
        world = await _says(sessions, uid, "来週の火曜日の15時は空いてますか？")
        mode, context = await _saved_state(sessions, uid)

    assert _asks_who(world) and mode == NAME_PHONE, world.text
    assert not context["draft"].get("setup_name"), "前の日の入力が残っている"
    assert WISH not in str(context.get("setup_wish_text")), "前の日の希望が残っている（Q43）"


@pytest.mark.asyncio
async def test_the_next_day_the_name_and_phone_are_taken_as_the_answer():
    async with clinic() as (sessions, _ids):
        await _registered(sessions, None, enabled=False)
        uid = _uid()
        await _left_halfway(sessions, uid)
        world = await _says(sessions, uid, f"{NAME} {PHONE}")
        (patient,) = await _rows(sessions, Patient)

    assert patient.line_id == uid and patient.line_autopilot_enabled, world.text
    assert "LINE連携が完了しました" in world.text
    assert "10:00" not in world.text, "前の日の希望を使った（Q43）"


@pytest.mark.parametrize("text", ["ありがとうございました", "すみません、10分遅れます", "はい", "駐車場はありますか？"])
@pytest.mark.asyncio
async def test_the_next_day_anything_else_gets_nothing(recording_on, text):
    """放っておかれた本人確認に、何日あとでも「リセットしました」と返さない。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _left_halfway(sessions, uid)
        recording_on(sessions)
        before = await _saved_state(sessions, uid)
        world = await _says(sessions, uid, text)
        after = await _saved_state(sessions, uid)
        records = await _rows(sessions, LineAutopilotLog)

    assert world.calls == [] and world.parsed == 0, world.text
    assert after == before and records == []


@pytest.mark.asyncio
async def test_a_picture_the_next_day_gets_nothing():
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _left_halfway(sessions, uid)
        world = await deliver(sessions, event(uid, "image"), rollout="autopilot")

    assert world.calls == []


@pytest.mark.asyncio
async def test_the_same_day_every_message_is_still_answered():
    """上の確かめが空振りしていないこと：その日のうちは、途中の人のお礼にも今の質問を続ける。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _says(sessions, uid, WISH)
        world = await _says(sessions, uid, "駐車場はありますか？")

    assert _asks_who(world), world.text
