"""LINE の重複の見分け（正解 H1）。

2026-12-14 本番の複製のテスト：いつもの の確認の［はい］から5秒後に押した、予約の確認の［はい］が
「同じ本文が8秒以内」として捨てられ、返事も予約も出なかった。
LINE の再送は同じ webhookEventId で来る（公式の資料）ので、再送はその ID で見分ける。
本文で見分けるのは同じボタン・同じ文の押し直しだけにする。
"""
from __future__ import annotations

import pytest

from app.api import line as line_api
from app.services import line_debounce
from app.services.line_debounce import is_duplicate_message


@pytest.fixture(autouse=True)
def _clean_state():
    line_debounce._RECENT_MESSAGES.clear()
    line_debounce._RECENT_EVENT_IDS.clear()
    yield
    line_debounce._RECENT_MESSAGES.clear()
    line_debounce._RECENT_EVENT_IDS.clear()


def test_redelivered_event_is_duplicate():
    assert is_duplicate_message("U1", "明日の10時に予約したい", event_id="01EVENT") is False
    assert is_duplicate_message("U1", "明日の10時に予約したい", event_id="01EVENT") is True


def test_redelivery_is_caught_even_after_the_text_window(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(line_debounce.time, "time", lambda: clock[0])
    assert is_duplicate_message("U1", "はい", event_id="01EVENT", scope="button:answer=yes&form=usual") is False
    clock[0] += 120  # 本文の8秒は過ぎている
    assert is_duplicate_message("U1", "はい", event_id="01EVENT", scope="button:answer=yes&form=usual") is True


def test_yes_to_the_next_confirm_is_not_duplicate():
    """いつもの の確認の［はい］のすぐ後の、予約の確認の［はい］は別の答え。"""
    assert is_duplicate_message("U1", "はい", event_id="01A", scope="button:answer=yes&form=usual") is False
    assert is_duplicate_message("U1", "はい", event_id="01B", scope="button:answer=yes&form=booking") is False


def test_double_tap_of_the_same_button_is_duplicate():
    assert is_duplicate_message("U1", "はい", event_id="01A", scope="button:answer=yes&form=booking") is False
    assert is_duplicate_message("U1", "はい", event_id="01B", scope="button:answer=yes&form=booking") is True


def test_same_text_typed_twice_is_still_duplicate():
    assert is_duplicate_message("U1", "キャンセルしたい", event_id="01A") is False
    assert is_duplicate_message("U1", "キャンセルしたい", event_id="01B") is True


def test_other_user_is_not_duplicate():
    assert is_duplicate_message("U1", "はい", event_id="01A") is False
    assert is_duplicate_message("U2", "はい", event_id="01B") is False


def test_button_scope_tells_confirm_forms_apart():
    token = line_api._BUTTON_ANSWER.set({"form": "usual", "answer": "yes"})
    try:
        usual = line_api._button_answer_scope()
    finally:
        line_api._BUTTON_ANSWER.reset(token)
    token = line_api._BUTTON_ANSWER.set({"form": "booking", "answer": "yes"})
    try:
        booking = line_api._button_answer_scope()
    finally:
        line_api._BUTTON_ANSWER.reset(token)
    assert usual and booking and usual != booking
    assert line_api._button_answer_scope() is None  # 文字で届いた受信
