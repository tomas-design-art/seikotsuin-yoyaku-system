"""LINE自動予約：候補を見たあとの別の時刻・日付の言い直しでも、名指しの担当だけを案内する（正解 D8・A4・CD48）と、
「このあとすぐ」と時間帯の言葉が一緒のとき（D16・A11）を、本物の PostgreSQL で固定する。

オーナーの判断：
- A4・D8：本人が担当を指名したらそちら。指名した担当で案内し、その担当で押さえる。
- D18：今日の予約が取れないときは、今日のうちに取れる形を案内する。患者さんが別の日を言うまで明日以降は案内しない。
- D16：「このあとすぐ」は、今日の15分後の最早の開始（A11）から。

Claude Code が決めたこと：
- CD48 を、候補を見たあとの別の時刻・時間帯・日付の言い直し（今日の話）にも当てはめる。指名の担当がいるとき、別の担当で埋めたり
  補ったりしない。今日にその担当の枠が無ければ「本日ご案内できる枠がございません」（CD46）。指名なし・いつもの担当・初回は
  今までどおり別の担当も並べる（CD32）。今日以外は今までどおり。
- 「このあとすぐ」と時間帯の言葉（夕方など）が同じ文にあるときは、時間帯の言葉を先にする（時刻を言っているときは時刻が先、と同じ）。

「いま」は 2026-12-22(火) 10:15 に固定する。AI の読み取りは「正しく読めた」ときの値に固定する（Gemini は呼ばない）。
"""
from __future__ import annotations

import pytest

from tests.test_line_change_cancel_real_db import clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_same_day_lead_real_db import TODAY, _now, _say_at, _state
from tests.test_line_today_options_real_db import (
    _ask,
    _candidates,
    _day_busy,
    _named,
    _no_tomorrow,
    _ready,
    _usual,
)
from tests.test_line_shorten_real_db import _block


def _found(state: dict) -> list[tuple[int, str]]:
    return [(c["practitioner_id"], c["start"]) for c in _candidates(state)]


def _time_only(time_text: str, **extra) -> dict:
    """候補を見たあと「17時でお願いします」と言った文の読み取り（担当は返さない・日付は言っていない）。"""
    return {"intent": "new", "has_reservation_intent": True, "time": time_text, "duration_minutes": 60, **extra}


async def _named_offer(sessions, ids, tokita_free, ueda_free):
    """時田先生で今日の15時から60分と言い、時田の今日の空きが tokita_free（15:00 は外す）のとき、案内が出た状態（案内の途中）。"""
    uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
    await _day_busy(sessions, ids["tokita"], *tokita_free)
    await _day_busy(sessions, ids["ueda"], *ueda_free)
    await _ask(sessions, uid, _now(10, 15), "時田先生で今日の15時から60分お願いします", _named("15:00"))
    state = await _state(sessions, uid)
    assert state["mode"] == "adjusting", state["mode"]
    assert {pid for pid, _start in _found(state)} <= {ids["tokita"]}, _found(state)
    return uid


# ─── 候補を見たあとの別の時刻（_offer_booking_near_time） ───


@pytest.mark.asyncio
async def test_named_other_time_that_is_free_adds_only_that_practitioners_neighbours():
    """時田先生で案内（16:10・17:00）を見たあと「17時5分で」：17:05 は時田が空いている（案内に無い時刻）。前後の空きを添えるが、上田の枠は並べない（D8・CD48）。"""
    async with clinic() as (sessions, ids):
        uid = await _named_offer(sessions, ids, [("16:10", "16:40"), ("17:00", "18:05")], [("15:00", "19:00")])
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "17時5分でお願いします", _time_only("17:05"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" not in text, text
    assert ids["ueda"] not in {pid for pid, _start in _found(state)}, _found(state)
    assert "17:05" in text, text
    assert _no_tomorrow(text)


@pytest.mark.asyncio
async def test_named_other_time_that_the_practitioner_cannot_take_never_adds_another_practitioner():
    """時田先生で案内を見たあと「10時20分で」（15分より前）：最早の 10:30 に時田は入らない。上田の枠を並べない（D8・CD48）。"""
    async with clinic() as (sessions, ids):
        uid = await _named_offer(sessions, ids, [("13:00", "14:30"), ("16:00", "17:00")], [("09:00", "21:00")])
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "10時20分でお願いします", _time_only("10:20"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" not in text, text
    assert ids["ueda"] not in {pid for pid, _start in _found(state)}, _found(state)
    assert _no_tomorrow(text)


@pytest.mark.asyncio
async def test_named_other_time_when_the_practitioner_has_only_an_earlier_slot_offers_that_one_and_not_another_practitioner():
    """時田先生の今日の空きが 16:00〜17:00 だけ。案内のあと「19時で」：19時に時田は入らない。時田の 16:00 だけを案内し、
    空いている上田は並べない。明日以降は案内しない（D8・CD48）。"""
    async with clinic() as (sessions, ids):
        uid = await _named_offer(sessions, ids, [("16:00", "17:00")], [("09:00", "21:00")])
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "19時でお願いします", _time_only("19:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" not in text, text
    assert _found(state) == [(ids["tokita"], "16:00")], _found(state)
    assert _no_tomorrow(text)


@pytest.mark.asyncio
async def test_named_other_time_when_nothing_is_left_today_says_no_slot_today_and_not_another_practitioner():
    """時田先生で案内を見たあと、時田の今日の空きが無くなった（その間に埋まった）。「19時で」：上田は空いているが並べない。
    「ご案内できる枠がございません」とおわびして何日かを聞く。明日以降は出さない（D8・CD46・CD48）。"""
    async with clinic() as (sessions, ids):
        uid = await _named_offer(sessions, ids, [("16:00", "17:00")], [("09:00", "21:00")])
        await _block(sessions, ids["tokita"], TODAY, "16:00", "17:00")
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "19時でお願いします", _time_only("19:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "ご案内できる枠がございません" in text, text
    assert "上田" not in text, text
    assert not _found(state), _found(state)
    assert _no_tomorrow(text)


@pytest.mark.asyncio
async def test_not_named_other_time_still_offers_another_practitioner_cd32():
    """指名なし（いつもの先生）は今までどおり：案内のあとの「17時で」に、別の担当（上田）の枠も並べる（CD32）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("16:10", "16:40"))
        await _day_busy(sessions, ids["ueda"], ("15:00", "19:00"))
        await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "17時でお願いします", _time_only("17:00"))
        state = await _state(sessions, uid)

    assert ids["ueda"] in {pid for pid, _start in _found(state)} or "上田" in _text(sent), (_found(state), _text(sent))


# ─── 日付の言い直し・日だけ ───


@pytest.mark.asyncio
async def test_named_day_only_today_offers_only_that_practitioner():
    """時田先生で今日の話をしているとき「今日の空きは？」：その日の候補は時田だけ（上田を並べない）。"""
    async with clinic() as (sessions, ids):
        uid = await _named_offer(sessions, ids, [("16:10", "16:40"), ("17:00", "18:00")], [("09:00", "21:00")])
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "今日の空きを教えてください", {"intent": "question", "date": TODAY.isoformat()}
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" not in text, text
    assert ids["ueda"] not in {pid for pid, _start in _found(state)}, _found(state)


# ─── 最初の1通で、時間帯だけ言った（初回の文の候補の道） ───


@pytest.mark.asyncio
async def test_named_today_time_band_offers_only_that_practitioner():
    """時田先生で「今日の夕方」：時田の夕方の枠だけ（上田の夕方を並べない）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
        await _day_busy(sessions, ids["tokita"], ("17:00", "18:00"))
        await _day_busy(sessions, ids["ueda"], ("16:00", "21:00"))
        sent, _ = await _say_at(
            sessions,
            uid,
            _now(10, 15),
            "時田先生で今日の夕方でお願いします",
            _named(None, time="17:00", constraints=["vague_time:夕方"]),
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" not in text, text
    assert ids["ueda"] not in {pid for pid, _start in _found(state)}, _found(state)


@pytest.mark.asyncio
async def test_named_today_date_only_offers_only_that_practitioner():
    """時田先生で「今日で」（時刻なし）：時田の空きだけ（上田を並べない）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
        await _day_busy(sessions, ids["tokita"], ("16:00", "18:00"))
        await _day_busy(sessions, ids["ueda"], ("11:00", "21:00"))
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "時田先生で今日お願いします", _named(None))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" not in text, text
    assert ids["ueda"] not in {pid for pid, _start in _found(state)}, _found(state)


# ─── 「このあとすぐ」と時間帯の言葉（D16・A11） ───


@pytest.mark.asyncio
async def test_right_away_with_a_time_band_word_offers_that_band_not_the_earliest_start():
    """「今日の夕方すぐ入れますか？」：時間帯（夕方）を言っている。最早の 10:30（次の予約まで45分）の短縮の案内（D16）に
    置き換えず、夕方（16時以降）の空きを案内する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("10:30", "11:15"), ("17:00", "19:00"))
        await _day_busy(sessions, ids["ueda"])
        sent = await _ask(
            sessions,
            uid,
            _now(10, 15),
            "今日の夕方すぐ入れますか？",
            _usual("10:30", constraints=["asap", "vague_time:夕方"]),
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "10:30" not in text, text
    assert all(start >= "16:00" for _pid, start in _found(state)), _found(state)
    assert _found(state), text


@pytest.mark.asyncio
async def test_right_away_without_a_time_band_word_still_starts_from_the_earliest_start():
    """「このあとすぐ60分いけますか？」（時間帯の言葉なし）は今までどおり、最早の 10:30 から（D16・A95）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("10:30", "11:15"), ("17:00", "19:00"))
        await _day_busy(sessions, ids["ueda"])
        sent = await _ask(sessions, uid, _now(10, 15), "このあとすぐ60分いけますか？", _usual("10:30"))

    assert "10:30" in _text(sent) and "45分" in _text(sent), _text(sent)
