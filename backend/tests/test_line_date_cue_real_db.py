"""LINE自動予約：日付を言っていない返事では、話していた日を動かさない（正解 E4）を、本物の PostgreSQL で固定する。

オーナーの判断：
- E4：患者さんが日付を言っていない返事（「14:30でお願いします」）では、話していた日を動かさない。
- 事実（日付・時刻・担当・分数）はプログラムが決め、AI は曖昧な読み取りだけ（6つの原則）。

Claude Code が決めたこと：
- CD56：日付の言い方の手がかり（今日・明日・あさって・来週・曜日・月日・「◯日」・「その日」・和暦／西暦の年つき）が文に無いのに
  AI が日付を返したときは、その日付を捨てて、話していた日を保つ（下書きの日・案内した候補の日）。
  時刻・施術時間・担当・メニューも、文に手がかりが無いのに AI が返した値で下書きを置きかえない。
  ボタンの返事・候補の番号の答え・［はい］の確認は今までどおり。

「いま」は 2026-12-22(火) 10:15 に固定する。AI の読み取りは、本物の Gemini の2回目（旅 J12）が返した値をまねる（揺れて今日の日付を返した版）。
"""
from __future__ import annotations

import pytest

from app.api import line as line_api
from tests.test_line_change_cancel_real_db import _buttons, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_same_day_lead_real_db import TODAY, _now, _press_at, _say_at, _state
from tests.test_line_shorten_real_db import TOMORROW
from tests.test_line_today_options_real_db import _candidates, _ready

# 旅 J12 の1通目「明日予約したいです」：AI は明日の日付を返す
_SAY_TOMORROW = {
    "intent": "new",
    "has_reservation_intent": True,
    "date": TOMORROW.isoformat(),
    "time": None,
    "duration_minutes": 60,
    "menu_name": "マッスルセラピー",
}
# 旅 J12 の3通目「午後でお願いします」：本物の Gemini が date に今日を返した（日付は言っていない）。
_AFTERNOON_WITH_TODAY = {
    "intent": "new",
    "has_reservation_intent": True,
    "practitioner": "時田",
    "date": TODAY.isoformat(),
    "time": "14:00",
    "duration_minutes": 60,
    "menu_hint": "マッスルセラピー",
    "constraints": ["duration:60", "ref_practitioner:previous", "window:12:00-24:00"],
    "polarity": "affirmative",
    "confidence": "high",
}


async def _tomorrow_offered(sessions, ids):
    uid, patient_id, _ = await _ready(sessions, ids)
    sent, _ = await _say_at(sessions, uid, _now(10, 15), "明日予約したいです", _SAY_TOMORROW)
    if (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual":
        sent, _ = await _press_at(sessions, uid, _now(10, 15), sent, "はい")
    state = await _state(sessions, uid)
    assert _candidates(state) and all(c["date"] == TOMORROW.isoformat() for c in _candidates(state)), _candidates(state)
    return uid, patient_id, sent


@pytest.mark.asyncio
async def test_j12_afternoon_without_a_date_keeps_the_day_being_discussed():
    """明日の候補を案内されたあとの「午後でお願いします」。AI が今日の日付を返しても、日付を言っていないので、明日のまま。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _tomorrow_offered(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "午後でお願いします", _AFTERNOON_WITH_TODAY)
        state = await _state(sessions, uid)

    found = _candidates(state)
    assert found, _text(sent)
    assert all(c["date"] == TOMORROW.isoformat() for c in found), [(c["date"], c["start"]) for c in found]
    assert state["draft"].get("date") in (None, TOMORROW.isoformat()), state["draft"].get("date")


@pytest.mark.asyncio
async def test_j12_the_day_is_still_the_discussed_day_when_the_offer_is_picked_and_confirmed():
    """日付を言っていない「午後でお願いします」のあと、案内された番号を選んで［はい］まで進むと、明日の枠で確定する（今日では確定しない）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _tomorrow_offered(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "午後でお願いします", _AFTERNOON_WITH_TODAY)
        sent, _ = await _say_at(sessions, uid, _now(10, 17), "1番でお願いします", {"intent": "other", "polarity": "none"})
        state = await _state(sessions, uid)
        confirm_text = _text(sent)

    assert state["draft"].get("date") == TOMORROW.isoformat(), state["draft"].get("date")
    assert f"{TOMORROW.month}/{TOMORROW.day}" in confirm_text, confirm_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said",
    ["あさっての午後でお願いします", "12/24の午後でお願いします", "24日の午後でお願いします", "12月24日の午後でお願いします", "二十四日の午後でお願いします", "木曜日の午後でお願いします", "来週の午後でお願いします"],
)
async def test_a_stated_other_day_still_moves_the_day(said):
    """日の言い方の手がかり（あさって・12/24・24日・12月24日・漢数字・曜日・来週）があるときは、AI が返した日付を採る（今までどおり）。"""
    other = TOMORROW.replace(day=TOMORROW.day + 1)
    parse = {**_AFTERNOON_WITH_TODAY, "date": other.isoformat()}
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _tomorrow_offered(sessions, ids)
        await _say_at(sessions, uid, _now(10, 16), said, parse)
        state = await _state(sessions, uid)

    assert state["draft"].get("date") == other.isoformat(), (said, state["draft"].get("date"))


# ─── 部品の単体：日付・時刻を言っていない文で AI の値を採らない（E4・CD56） ───

_DISCUSSED = {"date": "2026-12-17", "time": "10:00"}


def _parse(**values) -> dict:
    return {"intent": "new", "date": None, "time": None, **values}


@pytest.mark.parametrize("said", ["午後でお願いします", "お願いします", "はい", "それでお願いします", "もう少し遅い方がいいです", "マッスルセラピーで"])
def test_a_date_the_message_never_mentions_is_dropped_to_the_discussed_day(said):
    parsed = line_api.keep_unsaid_values(said, _parse(date="2026-12-16"), dict(_DISCUSSED))
    assert parsed["date"] is None
    assert parsed["date_inherited"] is True


@pytest.mark.parametrize(
    "said",
    [
        "明日の午後で", "明後日で", "あさってお願いします", "12/16でお願いします", "１２月１６日でお願いします", "16日でお願いします", "令和8年12月16日", "2026年12月16日",
        "R8.12.16", "十六日で", "十二月十六日で", "水曜でお願いします", "今日がいいです", "本日でお願いします", "来週でお願いします", "今から行けますか", "翌日でお願いします", "この日は無理です。別の日で",
    ],
)
def test_every_way_of_saying_a_day_keeps_the_ai_date(said):
    parsed = line_api.keep_unsaid_values(said, _parse(date="2026-12-16"), dict(_DISCUSSED))
    assert parsed["date"] == "2026-12-16", said


def test_the_ai_date_is_kept_when_no_day_was_being_discussed():
    """話していた日が無いときは、守る相手が無い（今までどおり）。"""
    assert line_api.keep_unsaid_values("午後でお願いします", _parse(date="2026-12-16"), {})["date"] == "2026-12-16"


def test_the_discussed_day_can_come_from_the_offered_candidates():
    offered = {"autopilot_offer": {"candidates": [{"date": "2026-12-17", "start": "10:00"}]}}
    assert line_api.keep_unsaid_values("午後でお願いします", _parse(date="2026-12-16"), offered)["date"] is None


def test_the_same_day_is_left_alone():
    parsed = line_api.keep_unsaid_values("午後でお願いします", _parse(date="2026-12-17"), dict(_DISCUSSED))
    assert parsed["date"] == "2026-12-17" and "date_inherited" not in parsed


def test_a_message_without_japanese_is_read_by_the_ai():
    assert line_api.keep_unsaid_values("Tomorrow afternoon please", _parse(date="2026-12-16"), dict(_DISCUSSED))["date"] == "2026-12-16"


@pytest.mark.parametrize("said", ["お願いします", "はい", "マッスルセラピーで", "明日でお願いします"])
def test_a_time_the_message_never_mentions_is_dropped_to_the_discussed_time(said):
    parsed = line_api.keep_unsaid_values(said, _parse(time="15:00"), dict(_DISCUSSED))
    assert parsed["time"] is None and parsed["time_inherited"] is True


@pytest.mark.parametrize("said", ["15時でお願いします", "15:00で", "午後でお願いします", "三時で", "お昼で", "もっと遅い時間", "3時半", "夕方で", "最後の枠で", "10時頃"])
def test_every_way_of_saying_a_time_keeps_the_ai_time(said):
    assert line_api.keep_unsaid_values(said, _parse(time="15:00"), dict(_DISCUSSED))["time"] == "15:00", said


def test_the_same_time_and_the_first_time_are_left_alone():
    assert line_api.keep_unsaid_values("お願いします", _parse(time="10:00"), dict(_DISCUSSED))["time"] == "10:00"
    assert line_api.keep_unsaid_values("お願いします", _parse(time="15:00"), {"date": "2026-12-17"})["time"] == "15:00"


@pytest.mark.parametrize("said", ["下周三下午", "星期五", "3月5号", "明早", "tomorrow 午後", "来月で", "月末で", "3日後", "一週間後"])
def test_chinese_and_mixed_ways_of_saying_a_day_keep_the_ai_date(said):
    """漢字だけの中国語や、英語まじりの文も、日の言い方として読む（点検 R3：日本語の文字の見分けが漢字を含むため）。"""
    assert line_api.keep_unsaid_values(said, _parse(date="2026-12-16"), dict(_DISCUSSED))["date"] == "2026-12-16", said


@pytest.mark.parametrize("said", ["30分後で", "30分前でお願いします", "30分ずらして", "もう少し後で", "下午3点", "3pm 午後"])
def test_shifting_and_foreign_ways_of_saying_a_time_keep_the_ai_time(said):
    """「30分後」のようにずらす言い方は、時刻の言い方として読む（点検 R3）。"""
    assert line_api.keep_unsaid_values(said, _parse(time="15:00"), dict(_DISCUSSED))["time"] == "15:00", said
