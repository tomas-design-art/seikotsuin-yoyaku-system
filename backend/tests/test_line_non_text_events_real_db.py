"""LINE自動予約：文字でない受信（画像・音声・動画・位置情報・ファイル・スタンプ）を、本物の PostgreSQL と
受け口 /webhook から固定する（正解 Q28・Q29・Q34・Q43・A8、原則4・原則6）。

決めごと：
  - 自動予約の人と本人確認の途中の人の画像・音声・動画・位置情報・ファイルには「文字でお送りください」の旨を一言返す。
    下書き・確認・候補・待ちの種類はそのまま残し、分からない返事の回数に数えない（原則6・Q28・Q34）
  - スタンプ：確認（はい／いいえ）を待っているときは同じ確認を1回だけ出し直し、続いたら返信せずに待つ（Q34・原則4）。
    それ以外（候補・質問・入力待ち・何も進んでいないとき）は返信しない（Q28・Q29）
  - 自動予約の対象でない人の画像には何もしない（A8）。スタンプからは本人確認を始める（A15・test_line_hello_entry_real_db.py）。
    入口を合言葉だけに戻したときは、どちらにも何もしない
Claude Code が決めたこと：
  - ボタンのある確認・候補の最中は、一言のあとに同じ質問をボタンごと付け直す（患者さんが何か送った時点で
    LINE の画面からボタンが消えるため）。ボタンの無い質問の最中は一言だけ
  - 続けて送られた画像には、一言を1回だけ返す

受け方は2つ（その場で処理する legacy・受信箱に入れてから処理する autopilot）。どちらでも同じに動くこと。
"""
from __future__ import annotations

import json
import time
from contextlib import ExitStack
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.api import line
from app.models.line_autopilot_log import LineAutopilotLog
from app.models.line_user_state import LineUserState
from app.models.line_webhook_event import LineWebhookEvent
from app.models.notification_log import NotificationLog
from app.models.patient import Patient
from app.services import autopilot_log, line_debounce
from app.services.line_state import FAILURE_KEY
from app.utils.datetime_jst import now_jst
from tests.test_line_change_buttons_real_db import _reserve, _setup
from tests.test_line_change_cancel_real_db import YES, _buttons, _day, _patient, _set_state, clinic, send, tap
from tests.test_line_confirm_and_buttons_real_db import _text, say
from tests.test_line_menu_real_db import _reservations, _variable_menus

KINDS = {"image": "画像", "video": "動画", "audio": "音声", "location": "位置情報", "file": "ファイル"}
PLEASE_WRITE = "文字でお送りください"
ROUTES = ["legacy", "autopilot"]


# ─── 受け口から1回の通知を通す ───


def _event(uid: str, kind: str, **message) -> dict:
    return {
        "type": "message",
        "webhookEventId": f"ev-{uuid4().hex}",
        "replyToken": f"reply-{uuid4().hex}",
        "timestamp": int(time.time() * 1000),
        "source": {"type": "user", "userId": uid},
        "message": {"id": uuid4().hex, "type": kind, **message},
    }


async def _receive(
    sessions, events: list[dict], route: str = "legacy", *, received_ago: int = 0, rounds: int = 1
) -> list[dict]:
    """LINE の受け口から通し、患者さんへ送ったもの（{"via", "messages"}）を返す。重複除けは本物を使う。
    AI（Gemini）・プロフィールの取得など、返信のほかの外への呼び出しがあれば失敗にする。"""
    out: list[dict] = []

    async def fake_post(_client, url, **kwargs):
        assert str(url).startswith("https://api.line.me/v2/bot/message/"), f"返信のほかを呼んだ: {url}"
        out.append({"via": str(url).rsplit("/", 1)[-1], "messages": (kwargs.get("json") or {}).get("messages") or []})
        return type("Response", (), {"status_code": 200, "text": "{}", "json": lambda self: {}})()

    async def fake_get(_client, url, **_kwargs):
        raise AssertionError(f"外へ取りに行った: {url}")

    request = SimpleNamespace(body=AsyncMock(return_value=json.dumps({"events": events}).encode()))
    with ExitStack() as stack:
        stack.enter_context(patch("app.api.line.settings.line_autopilot_enabled", True))
        stack.enter_context(patch("app.api.line.settings.line_inbox_rollout", route))
        stack.enter_context(patch("app.services.line_reply.settings.line_channel_access_token", "test-token"))
        stack.enter_context(patch("app.api.line._verify_signature", new=Mock()))
        stack.enter_context(patch("httpx.AsyncClient.post", new=fake_post))
        stack.enter_context(patch("httpx.AsyncClient.get", new=fake_get))
        stack.enter_context(patch("app.api.line.async_session", new=sessions))
        async with sessions() as db:
            await line.line_webhook(request, db, "signature")
        if received_ago:
            async with sessions() as db:
                for record in (await db.execute(select(LineWebhookEvent))).scalars():
                    record.received_at = now_jst() - timedelta(seconds=received_ago)
                await db.commit()
        for _ in range(rounds):  # 2回目からは、止まった1通のやり直し
            await line.process_pending_line_events()
    return out


def _all(out: list[dict]) -> list[dict]:
    return [message for sent in out for message in sent["messages"]]


async def _saved(sessions, uid: str) -> dict | None:
    """保存されている会話の状態を、読むだけで確かめる（get_user_state は読むと最後の時刻を書き換える）。"""
    async with sessions() as db:
        state = (
            await db.execute(select(LineUserState).where(LineUserState.line_user_id == uid))
        ).scalar_one_or_none()
        if state is None:
            return None
        context = dict(state.context_data or {})
        return {
            "mode": state.current_step,
            "draft": context.get("draft") or {},
            "request_id": context.get("request_id"),
            "last_prompt": context.get("last_prompt"),
            "failures": (context.get(FAILURE_KEY) or {}).get("count") or 0,
            "context": context,
        }


def _same_conversation(before: dict, after: dict) -> None:
    for key in ("mode", "draft", "request_id", "last_prompt", "failures"):
        assert after[key] == before[key], f"{key} が動いた: {before[key]} → {after[key]}"


async def _age_conversation(sessions, uid: str, **ago) -> None:
    async with sessions() as db:
        state = (await db.execute(select(LineUserState).where(LineUserState.line_user_id == uid))).scalar_one()
        state.context_data = {**state.context_data, "last_activity_at": (now_jst() - timedelta(**ago)).isoformat()}
        await db.commit()


@pytest.fixture(autouse=True)
def _forget_recent_messages():
    line_debounce._RECENT_MESSAGES.clear()
    line_debounce._RECENT_EVENT_IDS.clear()
    yield
    line_debounce._RECENT_MESSAGES.clear()
    line_debounce._RECENT_EVENT_IDS.clear()


# ─── 会話の途中を作る ───


async def _confirming(sessions) -> tuple[str, int, list[dict]]:
    """新しい予約の確認（はい／いいえ）を待っているところ。"""
    uid, patient_id = await _patient(sessions)
    await _setup(sessions)
    day = _day(9)
    asked, _ = await say(sessions, uid, f"{day.month}/{day.day}の15時から予約したいです",
                         {"intent": "new", "date": day.isoformat(), "time": "15:00"})
    assert [b.get("label") for b in _buttons(asked)] == ["はい", "いいえ"], asked
    assert (await _saved(sessions, uid))["mode"] in line._CONFIRM_FORM_MODES.values()
    return uid, patient_id, asked


async def _choosing(sessions) -> tuple[str, list[dict]]:
    """候補の日時のボタンが出ているところ。"""
    uid, _patient_id = await _patient(sessions)
    await _variable_menus(sessions)
    asked = await send(sessions, uid, "マッスルセラピーで予約したいです", {"intent": "new", "date": _day().isoformat()})
    assert (await _saved(sessions, uid))["mode"] == "adjusting"
    assert _buttons(asked)
    return uid, asked


async def _asked_for_a_day(sessions) -> tuple[str, list[dict]]:
    """希望の日時を聞いているところ（ボタンの無い質問）。"""
    uid, _patient_id = await _patient(sessions)
    await _setup(sessions)
    asked = await send(sessions, uid, "マッスルセラピーで予約したいです", {"intent": "new"})
    assert (await _saved(sessions, uid))["mode"] == "waiting_datetime"
    assert not _buttons(asked)
    return uid, asked


async def _idle(sessions) -> str:
    uid, _patient_id = await _patient(sessions)
    await _set_state(sessions, uid, "idle", {})
    return uid


# ─── 画像・音声・動画・位置情報・ファイル ───


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("kind", list(KINDS))
async def test_something_that_is_not_text_is_answered_with_a_request_to_write(kind, route):
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        out = await _receive(sessions, [_event(uid, kind)], route)
        after = await _saved(sessions, uid)

    assert len(out) == 1 and len(out[0]["messages"]) == 1, out
    assert PLEASE_WRITE in _text(_all(out)) and KINDS[kind] in _text(_all(out)), out
    assert after["mode"] == "idle" and after["draft"] == {} and after["failures"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_a_picture_during_a_confirmation_keeps_it_and_shows_the_same_buttons_again(route):
    async with clinic() as (sessions, _ids):
        uid, patient_id, asked = await _confirming(sessions)
        before = await _saved(sessions, uid)
        out = await _receive(sessions, [_event(uid, "image")], route)
        after = await _saved(sessions, uid)
        # 出し直したボタンで、そのまま予約まで進める
        yes = next(b for b in _buttons(_all(out)) if b["label"] == "はい")
        await tap(sessions, uid, yes["data"])
        booked = await _reservations(sessions, patient_id)

    assert len(out) == 1, "2回に分けて返信した（返信は1回しか使えない）"
    assert PLEASE_WRITE in _all(out)[0]["text"]
    assert _all(out)[1:] == asked[-1:], "今の確認をそのまま出し直していない"
    _same_conversation(before, after)
    assert [r.status for r in booked] == ["CONFIRMED"]


@pytest.mark.asyncio
async def test_a_voice_message_while_choosing_keeps_the_candidates_and_shows_them_again():
    async with clinic() as (sessions, _ids):
        uid, asked = await _choosing(sessions)
        before = await _saved(sessions, uid)
        out = await _receive(sessions, [_event(uid, "audio", duration=3000)])
        after = await _saved(sessions, uid)

    assert PLEASE_WRITE in _all(out)[0]["text"]
    assert _all(out)[1:] == asked[-1:]
    _same_conversation(before, after)


@pytest.mark.asyncio
async def test_a_location_while_a_question_without_buttons_waits_gets_only_the_one_line():
    async with clinic() as (sessions, _ids):
        uid, _asked = await _asked_for_a_day(sessions)
        before = await _saved(sessions, uid)
        out = await _receive(sessions, [_event(uid, "location", latitude=35.0, longitude=139.0)])
        after = await _saved(sessions, uid)

    assert len(_all(out)) == 1 and PLEASE_WRITE in _text(_all(out)), out
    _same_conversation(before, after)


@pytest.mark.asyncio
async def test_pictures_are_not_counted_as_answers_that_were_not_understood():
    """画像のあとの分からない返事は1回目として聞き直す（続いたら失敗、の数に画像を入れない）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id, _asked = await _confirming(sessions)
        for _ in range(3):
            line_debounce._RECENT_MESSAGES.clear()  # 時間を空けて送ったことにする
            await _receive(sessions, [_event(uid, "image")])
        sent, _ = await say(sessions, uid, "うーん", {"intent": "other", "has_reservation_intent": False})
        after = await _saved(sessions, uid)

    assert [b.get("label") for b in _buttons(sent)] == ["はい", "いいえ"], _text(sent)
    assert after["mode"] in line._CONFIRM_FORM_MODES.values()
    assert after["failures"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", sorted(line._AUTOPILOT_SETUP_MODES))
async def test_a_picture_during_the_identity_check_is_answered_and_the_input_waits(mode):
    async with clinic() as (sessions, _ids):
        uid = f"U-{uuid4().hex}"
        await _set_state(sessions, uid, mode, {"setup_name": "見本 花子"})
        before = await _saved(sessions, uid)
        out = await _receive(sessions, [_event(uid, "image")])
        after = await _saved(sessions, uid)

    assert PLEASE_WRITE in _text(_all(out)), out
    _same_conversation(before, after)


@pytest.mark.asyncio
async def test_the_retry_button_of_the_identity_check_is_shown_again_after_a_picture():
    async with clinic() as (sessions, _ids):
        uid = f"U-{uuid4().hex}"
        asked, _ = await say(sessions, uid, line.AUTOPILOT_SETUP_KEYWORD)
        assert [b.get("label") for b in _buttons(asked)] == ["入力をやり直す"]
        out = await _receive(sessions, [_event(uid, "image")])

    assert PLEASE_WRITE in _all(out)[0]["text"]
    assert _all(out)[1:] == asked[-1:]


@pytest.mark.asyncio
@pytest.mark.parametrize("ago", [{"days": 1}, {"days": 3}])  # 同じ日のうちは残す（Q43）ので、2時間前の例は外した
async def test_a_picture_after_the_conversation_expired_does_not_bring_the_old_question_back(ago):
    """途中の会話はその日のうちだけ（Q43）。古い確認は出し直さず一言だけ返し、次の文は「時間がたった」の案内を受ける。"""
    async with clinic() as (sessions, _ids):
        uid, patient_id, _asked = await _confirming(sessions)
        await _age_conversation(sessions, uid, **ago)
        out = await _receive(sessions, [_event(uid, "image")])
        told, _ = await say(sessions, uid, "はい", YES)
        after = await _saved(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert len(_all(out)) == 1 and PLEASE_WRITE in _text(_all(out)), out
    assert not _buttons(_all(out))
    assert told and after["mode"] == "idle" and after["draft"] == {}
    assert booked == [], "期限の切れた確認で予約した"


@pytest.mark.asyncio
async def test_a_picture_after_the_identity_check_expired_is_left_to_the_staff():
    """前の日に本人確認をやめた人の画像には何もしない（A8）。次に氏名と電話番号が届けば、はじめからやり直す（A14）。"""
    async with clinic() as (sessions, _ids):
        uid = f"U-{uuid4().hex}"
        await say(sessions, uid, line.AUTOPILOT_SETUP_KEYWORD)
        await _age_conversation(sessions, uid, days=1)
        out = await _receive(sessions, [_event(uid, "image")])
        told, _ = await say(sessions, uid, "見本 花子 090-0000-0000")

    assert _all(out) == [], out
    assert "ご本人の確認をはじめから" in _text(told), told


@pytest.mark.asyncio
async def test_a_late_reply_from_the_inbox_goes_out_as_a_push():
    """受信箱で1分より長く待った分は、返信の期限が切れているので push で送る（文字の返事と同じ）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id, asked = await _confirming(sessions)
        out = await _receive(sessions, [_event(uid, "image")], "autopilot", received_ago=300)

    assert [sent["via"] for sent in out] == ["push"], out
    assert PLEASE_WRITE in _all(out)[0]["text"] and _all(out)[1:] == asked[-1:]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["image", "sticker"])
async def test_the_question_shown_again_is_the_latest_one_even_when_it_went_out_as_a_push(kind):
    """push で送った確認も「いま聞いている質問」。ひとつ前の確認（15時）ではなく、いまの確認（16時）を出し直す。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id, old = await _confirming(sessions)
        day = _day(9)
        late = line._DEFERRED_REPLY_USER.set(uid)  # 返信の期限が切れている（返信用のトークンが使えない）
        try:
            asked, _ = await say(sessions, uid, f"{day.month}/{day.day}の16時でお願いします",
                                 {"intent": "new", "date": day.isoformat(), "time": "16:00"})
        finally:
            line._DEFERRED_REPLY_USER.reset(late)
        assert "16:00" in _text(asked) and [b.get("label") for b in _buttons(asked)] == ["はい", "いいえ"], asked
        out = await _receive(sessions, [_event(uid, kind)])

    assert _all(out)[-1:] == asked[-1:] != old[-1:]


# ─── 続けて送られた画像 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("together", [True, False], ids=["sent_as_a_set", "sent_one_by_one"])
async def test_several_pictures_in_a_row_get_one_line(route, together):
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        out: list[dict] = []
        for number in (2, 1, 3):  # まとめて送った画像は、番号の順に届くとは限らない
            extra = {"imageSet": {"id": "set-1", "index": number, "total": 3}} if together else {}
            out += await _receive(sessions, [_event(uid, "image", **extra)], route)

    assert len(out) == 1, f"同じ一言を{len(out)}回返した"


@pytest.mark.asyncio
async def test_a_picture_sent_again_later_is_answered_again():
    async with clinic() as (sessions, _ids):
        uid = await _idle(sessions)
        first = await _receive(sessions, [_event(uid, "image")])
        for key in list(line_debounce._RECENT_MESSAGES):
            line_debounce._RECENT_MESSAGES[key] -= 60
        second = await _receive(sessions, [_event(uid, "image")])

    assert len(first) == 1 and len(second) == 1


@pytest.mark.asyncio
async def test_two_patients_sending_pictures_at_once_are_both_answered():
    async with clinic() as (sessions, _ids):
        one, two = await _idle(sessions), await _idle(sessions)
        out = await _receive(sessions, [_event(one, "image"), _event(two, "image")])

    assert len(out) == 2


# ─── スタンプ ───


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_a_sticker_on_a_confirmation_shows_it_again_once_and_then_waits(route):
    async with clinic() as (sessions, _ids):
        uid, patient_id, asked = await _confirming(sessions)
        before = await _saved(sessions, uid)
        first = await _receive(sessions, [_event(uid, "sticker")], route)
        second = await _receive(sessions, [_event(uid, "sticker")], route)
        third = await _receive(sessions, [_event(uid, "sticker")], route)
        after = await _saved(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert _all(first) == asked[-1:], "同じ確認をそのまま出し直していない"
    assert second == [] and third == [], "続いたスタンプにも返信した"
    _same_conversation(before, after)
    assert booked == [], "スタンプを「はい」と読んで予約した"


@pytest.mark.asyncio
async def test_the_next_confirmation_can_be_shown_again_once_too():
    """「1回だけ」は確認ごと。返事をして次の確認に進んだら、そこでまた1回だけ出し直す。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id, _asked = await _confirming(sessions)
        await _receive(sessions, [_event(uid, "sticker")])
        day = _day(9)
        asked, _ = await say(sessions, uid, f"{day.month}/{day.day}の16時でお願いします",
                             {"intent": "new", "date": day.isoformat(), "time": "16:00"})
        assert [b.get("label") for b in _buttons(asked)] == ["はい", "いいえ"], _text(asked)
        first = await _receive(sessions, [_event(uid, "sticker")])
        second = await _receive(sessions, [_event(uid, "sticker")])

    assert _all(first) == asked[-1:] and second == []


@pytest.mark.asyncio
async def test_a_sticker_on_a_cancel_confirmation_does_not_cancel():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        await _reserve(sessions, patient_id, ids["tokita"], _day(), "11:00", 60, menus["muscle"])
        asked, _ = await say(sessions, uid, "キャンセルしたいです", {"intent": "cancel"})
        assert (await _saved(sessions, uid))["mode"] == "autopilot_cancel_confirm"
        first = await _receive(sessions, [_event(uid, "sticker")])
        second = await _receive(sessions, [_event(uid, "sticker")])
        kept = await _reservations(sessions, patient_id)

    assert _all(first) == asked[-1:] and second == []
    assert [r.status for r in kept] == ["CONFIRMED"]


@pytest.mark.asyncio
async def test_a_sticker_on_the_new_registration_confirmation_shows_it_again_once():
    """「新規登録として進めるか」も はい／いいえ の確認（Q34・Q36）。患者は作らない。"""
    async with clinic() as (sessions, _ids):
        uid = f"U-{uuid4().hex}"
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        asked, _ = await say(sessions, uid, "新規登録したいです 見本 花子 090-0000-0000")
        assert (await _saved(sessions, uid))["mode"] == "autopilot_setup_confirm_new", _text(asked)
        first = await _receive(sessions, [_event(uid, "sticker")])
        second = await _receive(sessions, [_event(uid, "sticker")])
        async with sessions() as db:
            patients = await db.scalar(select(func.count()).select_from(Patient))

    assert _all(first) == asked[-1:] and second == []
    assert patients == 0


@pytest.mark.asyncio
async def test_a_sticker_while_choosing_or_answering_a_question_gets_no_reply():
    async with clinic() as (sessions, _ids):
        choosing, _asked = await _choosing(sessions)
        waiting = f"U-{uuid4().hex}"
        await _set_state(sessions, waiting, "autopilot_setup_name_phone", {})
        idle = await _idle(sessions)
        for uid in (choosing, waiting, idle):
            before = await _saved(sessions, uid)
            assert await _receive(sessions, [_event(uid, "sticker")]) == []
            _same_conversation(before, await _saved(sessions, uid))


@pytest.mark.asyncio
async def test_a_sticker_after_the_conversation_expired_gets_no_reply_and_the_next_text_is_still_told_so():
    """古い確認は出し直さない。スタンプで会話が続いたことにもならず、次の文は「時間がたった」の案内を受ける（Q43）。"""
    async with clinic() as (sessions, _ids):
        uid, patient_id, _asked = await _confirming(sessions)
        await _age_conversation(sessions, uid, days=1)
        out = await _receive(sessions, [_event(uid, "sticker")])
        told, _ = await say(sessions, uid, "はい", YES)
        after = await _saved(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert out == []
    assert told and after["mode"] == "idle"
    assert booked == [], "期限の切れた確認で予約した"


# ─── 何もしない人 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES + ["all"])
@pytest.mark.parametrize("kind, open_to_all", [("image", True), ("image", False), ("sticker", False)])
async def test_someone_not_on_autopilot_gets_nothing(kind, open_to_all, route, monkeypatch):
    async with clinic() as (sessions, _ids):
        monkeypatch.setattr(line.settings, "line_autopilot_open_to_all", open_to_all)
        monkeypatch.setattr(autopilot_log, "ENABLED", True)
        monkeypatch.setattr(autopilot_log, "session_factory", lambda: sessions)
        stranger, linked = f"U-{uuid4().hex}", f"U-{uuid4().hex}"
        async with sessions() as db:
            db.add(Patient(name="記録 花子", line_id=linked, line_autopilot_enabled=False))
            await db.commit()
        out = await _receive(sessions, [_event(stranger, kind), _event(linked, kind)], route)
        states = [await _saved(sessions, uid) for uid in (stranger, linked)]
        async with sessions() as db:
            logs = await db.scalar(select(func.count()).select_from(LineAutopilotLog))
            notices = await db.scalar(select(func.count()).select_from(NotificationLog))

    assert out == [] and states == [None, None] and logs == 0 and notices == 0


@pytest.mark.asyncio
async def test_a_patient_the_staff_took_over_is_left_to_the_staff():
    """スタッフが「自分で返信」を選んで止めた人には、画像にも自動で返さない（今までと同じ）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        await _stop_by_staff(sessions, uid)
        out = await _receive(sessions, [_event(uid, "image")])
        after = await _saved(sessions, uid)

    assert out == [] and after["mode"] == "manual"


async def _stop_by_staff(sessions, uid: str) -> None:
    """管理者の「自分で返信」が残した状態（依頼の状態が manual_reply・会話が manual）。"""
    from app.services import line_state

    async with sessions() as db:
        request_id = "req-staff"
        await line_state.set_context_value(db, uid, "requests", {request_id: {"status": "manual_reply"}})
        await line_state.set_user_mode(db, uid, "manual", request_id)
        await db.commit()


# ─── 自動予約の記録 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["image", "sticker"])
async def test_the_record_says_what_kind_arrived_and_what_was_sent(kind, monkeypatch):
    async with clinic() as (sessions, _ids):
        monkeypatch.setattr(autopilot_log, "ENABLED", True)
        monkeypatch.setattr(autopilot_log, "session_factory", lambda: sessions)
        uid = await _idle(sessions)
        out = await _receive(sessions, [_event(uid, kind)])
        async with sessions() as db:
            logs = list((await db.execute(select(LineAutopilotLog))).scalars())

    assert [(log.event_type, log.received_text, log.error) for log in logs] == [(kind, None, None)]
    assert [step["kind"] for step in logs[0].steps].count("send") == len(out)
