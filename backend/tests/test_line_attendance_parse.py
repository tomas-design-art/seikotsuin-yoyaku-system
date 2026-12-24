"""来院に支障がある連絡の読み取り（正解 I6）：意味は AI が読み、コードは決まった値だけ受ける。"""
from __future__ import annotations

import pytest

from app.agents.line_parser import LINE_PARSE_PROMPT, _normalize_result


@pytest.mark.parametrize("value", ["unsure", "unsure_absent", "ok"])
def test_known_attendance_values_are_kept(value):
    assert _normalize_result({"attendance": value}, None, None)["attendance"] == value


@pytest.mark.parametrize("value", [None, "", "late", "cancel", 3, ["unsure"]])
def test_other_values_are_dropped(value):
    assert _normalize_result({"attendance": value}, None, None)["attendance"] is None


def test_the_prompt_asks_for_the_meaning_not_for_words():
    assert '"attendance"' in LINE_PARSE_PROMPT
    assert "意味" in LINE_PARSE_PROMPT.split("attendance:")[1][:80]
