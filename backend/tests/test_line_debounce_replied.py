"""すでに返事をした文を、次の文とまとめて読み取りへ渡さない（正解 B5）。

2026-12-20 本物の Gemini の3回目（J60）：「今日の15時にしたいです」に候補3つを返したあと、11秒後に
「30分でもだめですか？」を送ると、読み取りの本文が2文をつないだものになり、変更の確認（日時と施術時間）が出なかった。
読み取りの待ち時間のぶん、前の文の印が遅れて付き、11秒の間が10秒の内に入っていた。

決めたこと（Claude Code が決めたこと）：
- まとめるかは、LINE が付けた「受け取った時刻」で数える（読み取りや受け箱の順番待ちに左右されない）。
- 前の文への返事を送ったあとに届いた文は、まとめない。返事の前に届いた分け打ちは、処理が後になってもまとめる。
"""
from __future__ import annotations

from uuid import uuid4

import pytest

from app.api import line
from app.services import line_debounce
from app.services.line_debounce import (
    clear_debounce,
    mark_replied,
    merge_debounced_message,
)

FIRST = "今日の15時にしたいです"
SECOND = "30分でもだめですか？"


@pytest.fixture
def uid():
    user = f"U-debounce-{uuid4().hex}"
    clear_debounce(user)
    yield user
    clear_debounce(user)


def test_a_message_after_the_reply_is_not_merged_into_the_replied_one(uid):
    """J60 の型：返事は 100 + 4 秒、次の文は 100 + 9 秒に受け取った（10秒の内）。まとめない。"""
    merge_debounced_message(uid, FIRST, 100.0)
    mark_replied(uid, 104.0)
    assert merge_debounced_message(uid, SECOND, 109.0) == SECOND


def test_the_gap_is_counted_from_the_time_received_not_from_when_processing_finished(uid):
    """前の文の印は受け取った時刻。読み取りが遅れて処理に入っても、間は変わらない。"""
    merge_debounced_message(uid, "今日の", 100.0)
    # 11 秒後に受け取った分け打ち。処理が何秒遅れても、受け取りの間は10秒以上なのでまとめない
    assert merge_debounced_message(uid, "15時からで", 111.0) == "15時からで"


def test_split_typing_before_the_reply_is_still_merged(uid):
    """返事の前に続けて届いた分け打ちは、今までどおり1つにまとめる（元の目的）。"""
    merge_debounced_message(uid, "今日の", 100.0)
    assert merge_debounced_message(uid, "15時からで", 102.0) == "今日の\n15時からで"


def test_split_typing_received_before_the_reply_is_merged_even_if_processed_after_it(uid):
    """受け箱は1通ずつ順に処理する。2通目を受け取ったのが1通目への返事より前なら、処理が後でもまとめる。"""
    merge_debounced_message(uid, "今日の", 100.0)
    mark_replied(uid, 104.0)  # 1通目の処理が終わって返事済み
    assert merge_debounced_message(uid, "15時からで", 102.0) == "今日の\n15時からで"


def test_a_merge_makes_the_buffer_unreplied_again(uid):
    """まとめて足した分への返事はまだ。そのあいだに届いた3通目は、さらにまとめる。"""
    merge_debounced_message(uid, "今日の", 100.0)
    mark_replied(uid, 104.0)
    merge_debounced_message(uid, "15時から", 102.0)
    assert merge_debounced_message(uid, "30分で", 103.0) == "今日の\n15時から\n30分で"


def test_the_event_time_is_used_and_never_runs_ahead_of_now():
    assert line._event_received_epoch({"timestamp": 1_000_000}, 5000.0) == 1000.0
    assert line._event_received_epoch({"timestamp": 9_000_000_000}, 5000.0) == 5000.0
    assert line._event_received_epoch({}, 5000.0) == 5000.0
    assert line._event_received_epoch({"timestamp": "x"}, 5000.0) == 5000.0


@pytest.mark.asyncio
async def test_dispatch_marks_the_buffer_replied_when_a_reply_was_sent(uid, monkeypatch):
    """1通の処理で返事を送ったら、そのあとの文はまとめない。返事をしなかった処理では印を付けない。"""
    from unittest.mock import AsyncMock

    from app.services import line_reply

    monkeypatch.setattr("app.config.settings.line_autopilot_enabled", True, raising=False)
    monkeypatch.setattr(line.autopilot_log, "ENABLED", False)
    monkeypatch.setattr(line, "is_stopped_line", AsyncMock(return_value=False))
    sent = {"reply": True}

    async def fake_handler(event, db):
        merge_debounced_message(uid, event["message"]["text"], event["timestamp"] / 1000.0)
        box = line_reply._SENT_CAPTURE.get()
        if sent["reply"] and box is not None:
            box.append([{"type": "text", "text": "返事"}])

    monkeypatch.setattr(line, "_handle_text_message", fake_handler)

    def event(text: str, at: float) -> dict:
        return {
            "type": "message",
            "webhookEventId": f"ev-{uuid4().hex}",
            "timestamp": int(at * 1000),
            "source": {"userId": uid},
            "message": {"type": "text", "text": text},
        }

    now = line_debounce.time.time()
    # 返事をしなかった1通目：印は付かず、続けて届いた分け打ちはまとまる
    sent["reply"] = False
    await line._dispatch_line_event(event("今日の", now - 5), AsyncMock())
    assert line_debounce._DEBOUNCE_BUFFER[uid]["replied_at"] is None
    sent["reply"] = True
    await line._dispatch_line_event(event("15時から", now - 4), AsyncMock())
    assert line_debounce._DEBOUNCE_BUFFER[uid]["text"] == "今日の\n15時から"
    assert line_debounce._DEBOUNCE_BUFFER[uid]["replied_at"] is not None
    # 返事が済んだあとに（10秒の内で）届いた文は、まとめない
    await line._dispatch_line_event(event(SECOND, now + 3), AsyncMock())
    assert line_debounce._DEBOUNCE_BUFFER[uid]["text"] == SECOND


# ─── 受け取った時刻が、本物の処理（_handle_text_message）まで渡っていること ───


async def _deliver_through_real_merge(sessions, uid: str, text: str, received_at: float) -> list[str]:
    """まとめ（merge_debounced_message）を差し替えずに1通を処理し、読み取りに渡った本文を返す。"""
    from contextlib import ExitStack
    from unittest.mock import AsyncMock, patch

    from tests.test_line_change_cancel_real_db import _BASE_PARSE

    async def fake_post(_client, url, **kwargs):
        return type("Response", (), {"status_code": 200, "text": "ok"})()

    reader = AsyncMock(return_value={**_BASE_PARSE, "intent": "other", "has_reservation_intent": False})
    event = {
        "type": "message",
        "webhookEventId": f"ev-{uuid4().hex}",
        "timestamp": int(received_at * 1000),
        "replyToken": "reply-token",
        "source": {"userId": uid},
        "message": {"type": "text", "text": text},
    }
    with ExitStack() as stack:
        stack.enter_context(patch("app.api.line.settings.line_autopilot_enabled", True))
        stack.enter_context(patch("app.services.line_reply.settings.line_channel_access_token", "test-token"))
        stack.enter_context(patch("app.services.line_reply.httpx.AsyncClient.post", new=fake_post))
        stack.enter_context(patch("app.api.line._get_line_display_name", new=AsyncMock(return_value="記録 太郎")))
        stack.enter_context(patch("app.api.line.parse_line_message", new=reader))
        async with sessions() as db:
            await line._dispatch_line_event(event, db)
            await db.commit()
    return [call.args[0] for call in reader.await_args_list]


@pytest.mark.asyncio
async def test_the_real_handler_counts_the_gap_from_the_time_line_received_the_message():
    """処理に入った時刻ではなく、LINE が受け取った時刻で数える。

    2通目は1通目への返事の前に受け取った（受け箱では処理が返事のあとになる）。まとめて読む。
    3通目は返事のあとに受け取った（10秒の内）。まとめない。
    """
    import time

    from tests.test_line_change_cancel_real_db import _patient, clinic

    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        clear_debounce(uid)
        now = time.time()
        first = await _deliver_through_real_merge(sessions, uid, "今日の午後で", now - 9)
        second = await _deliver_through_real_merge(sessions, uid, "60分でお願いします", now - 8)
        third = await _deliver_through_real_merge(sessions, uid, "30分でもだめですか？", now + 5)
        clear_debounce(uid)

    assert first == ["今日の午後で"]
    assert second == ["今日の午後で\n60分でお願いします"]
    assert third == ["30分でもだめですか？"]
