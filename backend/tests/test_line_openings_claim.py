"""空きの質問への返事で、案内できない時刻を「空いている」と言わないこと（うその案内を送らない）。

AI の文は、渡した事実のどこかに出てくる時刻なら書けてしまう。患者さんが聞いた時刻（埋まっている）も事実に入って
いるので、「15:00は空いております」がそのまま送られ得た。空いているかどうかは、プログラムが数えた枠と照らす。
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services import line_composer


def _row(start: str, end: str, name: str = "時田") -> dict:
    return {
        "date": "2026-12-17", "start": start, "end": end, "start_time": start, "end_time": end,
        "practitioner_name": name, "label": f"12/17(木) {start}〜{end}（担当: {name}）",
    }


TAKEN = {
    "category": "availability", "date": "2026-12-17", "patient_message": "明日の15時は空いてますか？",
    "asked_start": "15:00", "asked_start_is_open": False,
    "available_candidates": [_row("10:00", "11:00"), _row("16:30", "17:30")],
}
DAY = {
    "date": "12/17(木)", "patient_message": "午後は？",
    "day_availability": {
        "date": "2026-12-17", "business_hours": "10:00〜21:00", "requested_duration_minutes": 60,
        "practitioners": [
            {"practitioner": "時田", "working": True, "working_hours": "10:00〜21:00",
             "open_blocks": ["13:00〜15:30"], "shorter_than_requested": ["18:00〜18:30(30分)"]},
            {"practitioner": "上田", "working": False},
        ],
    },
}


@pytest.mark.parametrize("facts,reply", [
    (TAKEN, "明日の15時は空いております。"),
    (TAKEN, "はい、15:00でしたらご案内可能です。"),
    (TAKEN, "15:00はお取りできます。ほかに16:30も空いております。"),
    (TAKEN, "10:00と15:00が空いております。"),
    (TAKEN, "11:00からでしたら空いております。"),
    ({**TAKEN, "available_candidates": []}, "15時は空いております。"),
    (DAY, "15:00でしたらお取りできます。"),
    (DAY, "18:00が空いております。"),
    (DAY, "21:00でしたらご案内できます。"),
])
def test_a_time_with_no_slot_is_not_called_open(facts, reply):
    assert line_composer._calls_an_occupied_time_open(facts, reply), reply


@pytest.mark.parametrize("facts,reply", [
    (TAKEN, "15:00は埋まっておりますが、16:30でしたら空いております。"),
    (TAKEN, "15:00は空いておりません。10:00〜11:00、16:30〜17:30でしたらご案内できます。"),
    (TAKEN, "申し訳ございません、15時はご案内できる枠がございません。"),
    (TAKEN, "ご希望の15時はあいにく空きがなく、16時30分からでしたらお取りできます。"),
    (DAY, "13:00、14:30でしたらお取りできます。"),
    (DAY, "13:00〜15:30の間で空きがございます。"),
    (DAY, "13:00から15:30まで空いております。"),
    ({"category": "hours", "date": "2026-12-17"}, "10:00から21:00まで診療しており、ご予約いただけます。"),
])
def test_a_true_answer_is_left_as_it_is(facts, reply):
    assert not line_composer._calls_an_occupied_time_open(facts, reply), reply


class _Gemini:
    """何度聞いても同じ文を返す AI。"""

    def __init__(self, text: str) -> None:
        self.text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def post(self, *_args, **_kwargs):
        body = {"candidates": [{"content": {"parts": [{"text": self.text}]}}]}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)


async def _reply(facts: dict, said: str, situation: str = "answer_question") -> str:
    async def quiet(*_args):
        return None

    with (
        patch("httpx.AsyncClient", new=lambda *_a, **_k: _Gemini(said)),
        patch("app.config.settings.gemini_api_key", new="test"),
        patch.object(line_composer, "_notify_fallback", new=quiet),
    ):
        return await line_composer.compose_reply(situation, facts)


@pytest.mark.asyncio
async def test_the_program_answers_with_the_real_openings_instead():
    text = await _reply(TAKEN, "明日の15時は空いております。")
    assert "15:00はご案内できる枠がございません" in text, text
    assert "12/17(木) 10:00〜11:00" in text and "16:30〜17:30" in text, text
    assert "お電話" not in text, text


@pytest.mark.asyncio
async def test_no_opening_at_all_is_told_without_calling_it_full():
    text = await _reply({**TAKEN, "available_candidates": []}, "15時は空いております。")
    assert "ございません" in text and "満席" not in text and "いっぱい" not in text, text


@pytest.mark.asyncio
async def test_a_true_answer_from_the_ai_is_sent_as_written():
    said = "15:00は埋まっておりますが、16:30でしたら空いております。"
    assert await _reply(TAKEN, said) == said


# ─── 空きを数えていない場面で「埋まっている」と言わない ───

# 会話テスト（2026-12-25）で実際に渡していた事実。空きは1つも数えていない
UNCOUNTED = {
    "patient_message": "やっぱ明日にして",
    "conversation_goal": "明日12/17の時田先生の空き枠を確認し、60分の予約が可能か案内する",
    "booking_form": {"filled": {"date": "2026-12-16", "time": "10:30"}, "missing": []},
}


@pytest.mark.parametrize("reply", [
    "明日12/17(木)の時田先生ですが、あいにく終日ご予約が埋まっております。",
    "明日は満席でございます。ほかのお日にちはいかがですか。",
    "あいにく明日は空きがございません。",
    "明日は予約がいっぱいです。",
    "その日は空いておりません。",
])
@pytest.mark.parametrize("situation", ["ask_datetime", "ask_date_for_time", "ask_missing", "small_talk"])
def test_a_day_nobody_counted_is_not_called_full(situation, reply):
    assert line_composer._calls_a_day_full_without_counting(situation, UNCOUNTED, reply), reply


@pytest.mark.parametrize("situation,facts,reply", [
    ("ask_datetime", UNCOUNTED, "ご希望の日時をお知らせください。空きをお調べいたします。"),
    ("ask_datetime", UNCOUNTED, "空き状況をお調べしますので、ご希望のお時間をお知らせください。"),
    ("ask_time_for_date", DAY, "17日は15:30以降が埋まっております。13:00はいかがでしょうか。"),
    ("answer_question", TAKEN, "15:00は埋まっておりますが、16:30でしたら空いております。"),
    ("no_candidates", {"patient_message": "明日は？"}, "あいにく空きがございませんでした。"),
    ("slot_taken", {"patient_message": "はい"}, "たった今、その枠が埋まってしまいました。"),
])
def test_a_counted_day_may_be_called_full(situation, facts, reply):
    assert not line_composer._calls_a_day_full_without_counting(situation, facts, reply), reply


@pytest.mark.asyncio
async def test_the_program_asks_the_date_instead_of_calling_the_day_full():
    text = await _reply(UNCOUNTED, "明日は終日ご予約が埋まっております。", situation="ask_datetime")
    assert "埋まって" not in text and "日時" in text, text
