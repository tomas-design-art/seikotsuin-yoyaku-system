"""AI が「元の予約の日時」の欄に、教えてある今の日時を書き写しても、元の予約の話とは読まない。

本物の Gemini は、読み取りの1割あまりで current_date・current_time に「今」を入れて返す（2026-12-31 に数えた）。
取消の確認への「はい、12/17と12/18の2件です」が、別の予約の変更の話と読まれ、「キャンセルはいたしません」と返していた。
"""
from datetime import timedelta

import pytest

from app.agents import line_parser
from app.config import settings
from app.utils.datetime_jst import now_jst
from tests.test_line_hotpepper_guidance_verify_real_db import (
    _said,
    _statuses,
    _text,
    _two,
    _wish,
    clinic,
    send,
)


async def _read(monkeypatch, words: str, **said_by_ai) -> dict:
    """AI の答えをこう決めたときの、読み取りの結果。"""

    async def answer(*_args, **_kwargs):
        return {"intent": "new", "polarity": "affirmative", "confidence": "high", **said_by_ai}

    with monkeypatch.context() as patched:
        patched.setattr(settings, "gemini_api_key", "見本", raising=False)
        patched.setattr(line_parser, "_ai_parse", answer)
        return await line_parser.parse_line_message(words)


def _clock(minutes_ago: int = 0) -> tuple[str, str]:
    now = now_jst() - timedelta(minutes=minutes_ago)
    return now.date().isoformat(), now.strftime("%H:%M")


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes_ago", [0, 1])
@pytest.mark.parametrize("words", ["予約お願いします", "はい、12/17と12/18の2件です", "12/17の予約を取り消してください"])
async def test_the_clock_is_not_a_booking(monkeypatch, words, minutes_ago):
    today, clock = _clock(minutes_ago)
    parsed = await _read(monkeypatch, words, current_date=today, current_time=clock)
    assert (parsed["current_date"], parsed["current_time"]) == (None, None)
    assert not [c for c in parsed["constraints"] if c.startswith("current_")]


@pytest.mark.asyncio
async def test_what_the_patient_said_stays(monkeypatch):
    today, clock = _clock()
    hour, minute = clock.split(":")
    tomorrow = (now_jst().date() + timedelta(days=1)).isoformat()
    for words, current in [
        (f"今日の{int(hour)}時{minute}分の予約をキャンセルしたいです", (today, clock)),  # ちょうど今の予約を言っている
        ("今日はちょっと難しいです", (today, None)),
        ("明日の今ごろの予約を変更したいです", (tomorrow, clock)),
        ("今日の夜の予約を変更したいです", (today, (now_jst() + timedelta(hours=3)).strftime("%H:%M"))),
    ]:
        parsed = await _read(monkeypatch, words, intent="cancel", current_date=current[0], current_time=current[1])
        assert (parsed["current_date"], parsed["current_time"]) == current, words


@pytest.mark.asyncio
async def test_yes_with_both_dates_is_not_a_change(monkeypatch):
    async with clinic() as (sessions, ids):
        uid, first, second, one, two = await _two(sessions, ids)
        await send(sessions, uid, "両方キャンセルしたいです", _wish("cancel"))
        words = f"はい、{_said(first)}と{_said(second)}の2件です"
        today, clock = _clock()
        parsed = await _read(
            monkeypatch, words, date=first.isoformat(), current_date=today, current_time=clock
        )
        text = _text(await send(sessions, uid, words, parsed))
        assert "キャンセルはいたしません" not in text and "変更" not in text, text
        assert "2件" in text or await _statuses(sessions, one, two) == ["CANCELLED", "CANCELLED"], text
