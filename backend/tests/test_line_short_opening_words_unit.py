"""短い空き枠を案内する文と、その案内への聞き返しの読み分け（正解 D23・D24）の、DB を使わない部品のテスト。

オーナーの判断（2026-12-25）：希望の施術時間が取れない日は、「もう○○時から○分しか空いておりません。申し訳ございません」の
ように、空きの事情を先に伝える。短い施術時間を押しつけているように聞こえる言い方にしない。
"""
from __future__ import annotations

import pytest

from app.api import line as line_api
from app.services import shorten_offer, spoken_minutes
from app.services.reply_plan import plan_for

_WED = "12/23(水)"


def _stated(text: str) -> int | None:
    return spoken_minutes.stated_length(text, shortest=10, longest=180)


# ─── 案内した枠の長さを指しているだけの分数は、施術時間の希望ではない（D24） ───


@pytest.mark.parametrize(
    "text",
    [
        "もう20分枠以外空いてないってこと？！",
        "20分以外は？",
        "20分のコース以外でお願いします",
        "20分しか空いてないの？",
        "20分しかあいてないんですね",
        "20分しか取れないんですか？",
        "20分しか取れないってこと？",
        "20分しかないの",
        "20分だけですか？",
        "20分だけなの？",
        "20分のみですか",
        "20分だと短いです",
        "20分ではちょっと足りないです",
        "20分じゃなくて",
        "1時間しか空いてないの？",
    ],
)
def test_a_length_that_points_at_the_offer_is_not_a_wish(text):
    assert _stated(text) is None
    assert spoken_minutes.lengths_are_not_wished(text)
    # AI が案内した分数を希望として返してきても採らない
    assert line_api._stated_duration(text, {"duration_minutes": 20}) is None
    assert line_api._stated_change_minutes(text, {"duration_minutes": 20}) is None


@pytest.mark.parametrize(
    "text, minutes",
    [
        ("20分でお願いします", 20),
        ("20分だけでもお願いします", 20),
        ("20分だけお願いします", 20),
        ("20分枠でお願いします", 20),
        ("30分しか取れないんですけど大丈夫ですか", 30),
        ("30分しか時間がなくて", 30),
        ("20分しか無理なので、20分でお願いします", 20),
        ("20分だと短いので40分", 40),
        ("20分じゃなくて60分で", 60),
        ("20分以外、できれば40分で", 40),
        ("30分でもだめですか？", 30),
        ("やっぱり60分でお願いします", 60),
        ("1時間でお願いします", 60),
    ],
)
def test_a_wished_length_is_still_read(text, minutes):
    assert _stated(text) == minutes
    assert not spoken_minutes.lengths_are_not_wished(text)


def test_a_text_without_a_length_says_nothing_about_lengths():
    assert not spoken_minutes.lengths_are_not_wished("ほかは？")


# ─── 「ほかには？」「それしか空いてないの？」（D24） ───


@pytest.mark.parametrize(
    "text",
    [
        "もう20分枠以外空いてないってこと？！",
        "15:40以外の時田先生は？",
        "15時40分以外ないですか",
        "それ以外は？",
        "それしか空いてないの？",
        "20分しか空いてないんですか",
        "もうそこしかないの？",
        "ほかは？",
        "他にありますか",
        "ほかに空いてる時間はないですか？",
        "ほかの時間はないんですか？",
        "別の時間はありますか",
        "それだけですか？",
        "それだけ？",
        "20分だけですか？",
        "20分だと短いです",
        "20分は短すぎます",
        "もう少し長くできませんか",
        "もっと長い時間は無理ですか",
    ],
)
def test_asking_what_else_is_open_is_read_by_the_rule(text):
    assert shorten_offer.asks_what_else(text)


@pytest.mark.parametrize(
    "text",
    [
        "20分でお願いします",
        "20分だけでもお願いします",
        "15:40でお願いします",
        "1番でお願いします",
        "はい",
        "ほかの日は？",
        "他の日で空いてるところありますか",
        "別の日にします",
        "ほかの曜日は？",
        "来週のほかの日は空いてますか",
        "時田先生以外は？",
        "院長以外でもいいです",
        "ほかの先生は空いてますか？",
        "他の人は？",
        "ほかに持ち物はありますか？",
        "他にメニューはありますか",
        "20分はいくらですか？",
        "ほかの料金は？",
        "平日しか行けないです",
        "30分しか取れないんですけど",
        "",
    ],
)
def test_other_wishes_are_not_taken_as_asking_what_else(text):
    assert not shorten_offer.asks_what_else(text)


@pytest.mark.parametrize(
    "text, agrees",
    [
        ("もう20分枠以外空いてないってこと？！", True),
        ("それしか空いてないの？", True),
        ("それだけですか？", True),
        ("20分だけなの？", True),
        ("ほかの時間はないんですか？", True),
        ("15:40以外の時田先生は？", False),
        ("ほかは？", False),
        ("ほかに空いてますか？", False),
        ("20分だと短いです", False),
    ],
)
def test_a_yes_goes_first_only_when_the_question_is_answered_by_yes(text, agrees):
    assert shorten_offer.answered_by_yes(text) is agrees


# ─── 案内の一文（D23）。開始時刻と分数はコードが決める ───


@pytest.mark.parametrize(
    "openings, teacher, scope, more, said",
    [
        ([("15:40", 20)], "時田先生", "", False, f"{_WED}の時田先生は、もう15:40から20分しか空いておりません。"),
        ([("14:40", 20), ("15:40", 20)], "時田先生", "", False, f"{_WED}の時田先生は、もう20分のお時間しか空いておりません。"),
        ([("11:00", 40), ("09:30", 20)], "時田先生", "", False, f"{_WED}の時田先生は、もう長くても40分のお時間しか空いておりません。"),
        ([("11:00", 40)], "時田先生", "", True, f"{_WED}の時田先生は、もう長くても40分のお時間しか空いておりません。"),
        ([("15:40", 20)], "", "", False, f"{_WED}は、もう15:40から20分しか空いておりません。"),
        ([("15:40", 20)], "時田先生", "午後", False, f"{_WED}の午後ですと、時田先生はもう15:40から20分しか空いておりません。"),
        ([("15:40", 20)], "", "13:00以降", False, f"{_WED}の13:00以降ですと、もう15:40から20分しか空いておりません。"),
    ],
)
def test_the_note_tells_how_little_is_left(openings, teacher, scope, more, said):
    assert shorten_offer.only_short_note(openings, day=_WED, teacher=teacher, scope=scope, more=more) == said


def _row(start: str, name: str = "見本 時田", minutes: int = 20) -> dict:
    return {
        "date": "2026-12-23",
        "start": start,
        "duration_minutes": minutes,
        "practitioner_name": name,
        "label": f"{_WED} {start}〜（担当: {name}）",
    }


def _list_plan():
    note = f"{_WED}の見本 時田先生は、もう15:40から20分しか空いておりません。申し訳ございません。"
    return plan_for(
        "offer_alternatives",
        {
            "alternatives": [_row("15:40"), _row("09:15", "見本 上田", 60)],
            "show_minutes": True,
            "fit_note": note,
            "fit_keep": list(shorten_offer.ONLY_SHORT_KEEP),
            "other_day": True,
        },
    )


def _confirm_plan():
    note = f"{_WED}の見本 時田先生は、もう15:40から20分しか空いておりません。申し訳ございません。"
    return line_api._fit_confirm_plan_for(_row("15:40"), 20, unavailable_note=note, if_short=True, other_day=True)


@pytest.mark.parametrize("make", [_list_plan, _confirm_plan])
@pytest.mark.parametrize(
    "said, instead",
    [
        ("もう15:40から20分しか空いておりません", "15:40から20分でご案内いたします"),
        ("申し訳ございません。", ""),
        ("ほかの日", "お時間"),
    ],
)
def test_wording_that_drops_the_circumstances_is_rejected(make, said, instead):
    """AI が言い回しを整えて、空きの事情・おわび・ほかの日も選べることを落としたら、整える前の文を送る。"""
    plan = make()
    whole = plan.render()
    assert said in whole, whole
    assert plan.rejects(whole) is None
    assert plan.rejects(whole.replace(said, instead))


def test_the_single_opening_is_asked_as_a_choice():
    text = _confirm_plan().render()
    assert "短いお時間でもよろしければ" in text and "15:40〜" in text and text.count("ご予約されますか") == 1, text
    assert "ほかの日をご希望でしたら、日にちをお知らせください。" in text, text
