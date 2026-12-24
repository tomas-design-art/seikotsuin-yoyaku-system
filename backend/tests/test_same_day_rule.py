"""今日は受け取った時刻の15分後から（正解 A11）の判定部品と、足し漏れを止める構造のテスト。"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import pytest

from app.services import same_day_rule as rule
from app.utils.datetime_jst import JST

APP = Path(__file__).resolve().parent.parent / "app"


def _t(hour: int, minute: int, second: int = 0, day: int = 4) -> datetime:
    return datetime(2026, 9, day, hour, minute, second, tzinfo=JST)


def test_the_lead_is_defined_once_as_15_minutes():
    assert rule.SAME_DAY_LEAD_MINUTES == 15
    assert rule.LINE_MINUTE_STEP == 5


@pytest.mark.parametrize(
    "now, expected",
    [
        (_t(10, 15), 10 * 60 + 30),  # オーナーの例
        (_t(10, 0, 40), 10 * 60 + 15),  # 秒は見ない
        (_t(10, 7), 10 * 60 + 25),  # 5分刻みに切り上げ
        (_t(10, 16), 10 * 60 + 35),
        (_t(23, 50), 24 * 60 + 5),
    ],
)
def test_earliest_same_day_start_is_15_minutes_after_now_rounded_up_to_5(now, expected):
    assert rule.earliest_same_day_start_min(now) == expected


def test_format_earliest_start():
    assert rule.format_earliest_start(_t(10, 15)) == "10:30"
    assert rule.format_earliest_start(_t(23, 50)) == ""


def test_is_too_soon_does_not_round_to_5_minutes_and_counts_only_today():
    now = _t(10, 15, 30)
    assert rule.is_too_soon(_t(10, 29), now) is True
    assert rule.is_too_soon(_t(10, 30), now) is False
    assert rule.is_too_soon(_t(10, 32), now) is False  # 5分刻みにしない
    assert rule.is_too_soon(_t(9, 0), now) is True  # すでに過ぎた時刻も近すぎる
    assert rule.is_too_soon(_t(10, 20, day=5), now) is False  # 明日は従来どおり


def test_is_already_started():
    now = _t(10, 30, 20)
    assert rule.is_already_started(_t(10, 30), now) is True
    assert rule.is_already_started(_t(10, 31), now) is False
    assert rule.is_already_started(_t(9, 0, day=5), now) is False


def test_change_rule_only_blocks_moving_earlier_into_the_lead():
    now = _t(10, 0)
    old = _t(10, 20)
    assert rule.is_blocked_for_change(_t(10, 20), old, now) is False  # 開始が同じ
    assert rule.is_blocked_for_change(_t(10, 5), old, now) is True  # 前倒しで15分以内
    assert rule.is_blocked_for_change(_t(10, 15), old, now) is False  # 前倒しだが15分後
    assert rule.is_blocked_for_change(_t(10, 25), old, now) is False  # 遅らせる
    assert rule.is_blocked_for_change(_t(15, 0, day=5), old, now) is False  # 明日へ
    assert rule.is_blocked_for_change(_t(9, 30), _t(9, 0), _t(10, 0)) is True  # 遅らせても過ぎた時刻へは動かさない


def test_confirm_counts_15_minutes_from_the_announcement_not_from_the_yes():
    """10:15 に 10:30 を案内。10:22 の「はい」は通る（案内から15分あった）。10:31 の「はい」は開始を過ぎている。"""
    announced = _t(10, 15)
    rule.assert_start_allowed_at_confirm(_t(10, 30), now=_t(10, 22), announced_at=announced)
    with pytest.raises(rule.SameDayLeadError):
        rule.assert_start_allowed_at_confirm(_t(10, 30), now=_t(10, 31), announced_at=announced)
    with pytest.raises(rule.SameDayLeadError):
        rule.assert_start_allowed_at_confirm(_t(10, 30), now=_t(10, 40), announced_at=announced)
    # 案内から15分に足りない開始は、案内の時刻が古くても通さない
    with pytest.raises(rule.SameDayLeadError):
        rule.assert_start_allowed_at_confirm(_t(10, 25), now=_t(10, 16), announced_at=announced)
    # 案内の時刻が分からなければ、過ぎていないことだけを見る
    rule.assert_start_allowed_at_confirm(_t(10, 30), now=_t(10, 22), announced_at=None)
    with pytest.raises(rule.SameDayLeadError):
        rule.assert_start_allowed_at_confirm(_t(10, 30), now=_t(10, 31), announced_at=None)


def test_parse_announced_at():
    assert rule.parse_announced_at("2026-09-04T10:15:00+09:00") == _t(10, 15)
    assert rule.parse_announced_at("") is None
    assert rule.parse_announced_at("not a time") is None


# ─── 足し漏れを構造で止める ───


def test_line_py_never_calls_the_plain_find_best_practitioner():
    """LINE の道（api/line.py）は、15分の見張りが入った包みだけを呼ぶ。素の関数を呼ぶと、近すぎる時刻が通る。"""
    source = (APP / "api" / "line.py").read_text(encoding="utf-8")
    calls = re.findall(r"(?<![\w])find_best_practitioner\(", source)
    assert calls == [], "api/line.py に素の find_best_practitioner( の呼び出しが残っている"
    assert "find_best_practitioner_for_line(" in source


def test_the_clock_plus_lead_is_not_computed_by_hand_in_slot_scorer():
    """今日の下限を現在時刻から自前で計算しない。same_day_rule の関数だけを通す。"""
    source = (APP / "services" / "slot_scorer.py").read_text(encoding="utf-8")
    assert not re.search(r"now\.hour\s*\*\s*60\s*\+\s*now\.minute", source)
    assert "earliest_same_day_start_min" in source


def test_staff_and_hotpepper_and_public_paths_do_not_import_the_rule():
    """スタッフの予約表・ホットペッパー・HP予約・Web チャット・サービス層は、15分の規則を使わない（CD28）。"""
    for relative in (
        "api/reservations.py",
        "api/hotpepper.py",
        "api/public.py",
        "api/web_reserve.py",
        "services/reservation_service.py",
        "services/chatbot_service.py",
        "services/hotpepper_mail.py",
    ):
        path = APP / relative
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        assert "same_day_rule" not in text, relative
        assert "find_best_practitioner_for_line" not in text, relative


def _variable_menu():
    from types import SimpleNamespace

    return SimpleNamespace(duration_minutes=30, max_duration_minutes=60)


def test_line_accepts_five_minute_durations_but_the_web_reserve_validator_stays_ten_minutes():
    """施術時間の5分刻み（CD43）は LINE だけ。ホームページの予約が使う判定は10分刻みのまま（CD28）。"""
    from app.api import line

    menu = _variable_menu()
    assert line._is_valid_duration_for_line_menu(menu, 45) is True
    assert line._is_valid_duration_for_menu(menu, 45) is False
    assert line._is_valid_duration_for_menu(menu, 40) is True


def test_a_fixed_length_menu_keeps_only_its_own_minutes_on_line():
    from types import SimpleNamespace

    from app.api import line

    fixed = SimpleNamespace(duration_minutes=15, max_duration_minutes=None)
    assert line._is_valid_duration_for_line_menu(fixed, 15) is True
    assert line._is_valid_duration_for_line_menu(fixed, 20) is False
