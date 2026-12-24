"""短縮の案内（正解 D16・D17）の、DB を使わない部品のテスト。

オーナーの判断（2026-12-19）：判定はプログラム、AI は読み取りと言い回しだけ。言い回しの AI が、案内した
候補に無い時刻・分数を書いたら止める（開始時刻と分数は、空きからプログラムが決める事実）。
"""
from __future__ import annotations

import pytest

from app.agents.line_parser import _rule_constraints
from app.services import shorten_offer
from app.services.reply_plan import ReplyPlan


@pytest.mark.parametrize(
    "text",
    ["このあとすぐお願いします", "今からいけますか", "今すぐ診てほしい", "この後すぐに予約したい", "直近で取れますか"],
)
def test_right_away_wording_is_recognised(text):
    assert shorten_offer.right_away_requested(text)


@pytest.mark.parametrize("text", ["これからよろしくお願いします", "今日の15時からお願いします", "明日お願いします", ""])
def test_ordinary_wording_is_not_right_away(text):
    assert not shorten_offer.right_away_requested(text)


@pytest.mark.parametrize("text", ["短い時間でもいいのでできませんか？", "短くてもいいです", "短めでも大丈夫です"])
def test_a_flexible_length_is_read_by_the_rule(text):
    assert "duration_flexible" in (_rule_constraints(text) or [])


def _plan() -> ReplyPlan:
    return shorten_offer.fit_confirm_plan(
        day="本日 12/22(火)", day_key="12/22", start="15:30", minutes=30,
        practitioner_name="見本 時田", min_minutes=20,
    )


def test_the_plan_states_start_minutes_practitioner_and_asks_once():
    text = _plan().render()
    assert "15:30" in text and "30分" in text and "見本 時田先生" in text
    assert "20分でも" in text and text.count("ご予約されますか") == 1


def test_a_polished_text_that_keeps_the_skeleton_passes():
    plan = _plan()
    assert plan.rejects(plan.render()) is None


@pytest.mark.parametrize("wrong", ["16:00", "10分", "45分"])
def test_strict_times_rejects_a_time_or_minutes_not_in_the_skeleton(wrong):
    plan = _plan()
    assert plan.rejects(plan.render() + f"（{wrong}）")


def test_shorter_ladder_never_goes_below_the_floor():
    assert shorten_offer.shorter_minutes(45, 20) == [30, 20]
    assert shorten_offer.shorter_minutes(30, 20) == [20]
    assert shorten_offer.shorter_minutes(20, 20) == []
    assert shorten_offer.shorter_minutes(45, 30) == [30]


def _buttons_plan() -> ReplyPlan:
    """案内が2つ以上のとき（候補ボタン）の骨格。分数を見せる案内（D16・D17）は、時刻・分数を厳しく見る。"""
    from app.services.reply_plan import plan_for

    candidates = [
        {"start": "15:30", "label": "12/22(火) 15:30〜（担当: 時田）", "duration_minutes": 30, "shortened": True},
        {"start": "16:00", "label": "12/22(火) 16:00〜（担当: 上田）", "duration_minutes": 60, "shortened": False},
    ]
    plan = plan_for("offer_alternatives", {"alternatives": candidates, "show_minutes": True})
    assert plan is not None
    return plan


def test_the_buttons_plan_shows_the_minutes_and_rejects_a_time_or_minutes_not_in_it():
    plan = _buttons_plan()
    text = plan.render()
    assert "15:30" in text and "30分" in text and "60分" in text
    assert plan.rejects(text) is None
    # 数字の1つずつは骨格にあるが、時刻・分数としては骨格に無い（「15:30」と「60分」しか無いところの「16:30」）
    assert plan.rejects(text + "（16:30からでも）")
    assert plan.rejects(text + "（15:00からでも）")
