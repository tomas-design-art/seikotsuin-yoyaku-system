"""空き枠の案内（正解 D21・D22）を、会話テスト（2026-12-25・本物の AI）で外れた言い方のまま、本物の PostgreSQL で固定する。

AI の読み取りは、会話テストで実際に返ってきた値を写している（Gemini は呼ばない）。単純な読み取りだけで試すと、
担当の言い直し・別の日へ早める依頼・「延長」の読み違いを見落とす。「いま」は 2026-12-22(火) 10:15 に固定する。
"""
from __future__ import annotations

import pytest

from app.api import line as line_api
from tests.test_line_change_buttons_real_db import _get
from tests.test_line_change_cancel_real_db import _buttons, clinic
from tests.test_line_change_shorten_real_db import _ready, _span
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_longest_openings_real_db import (
    DAY,
    NEXT_DAY,
    _busy_day,
    _busy_tokita,
    _offered,
    _shown,
    _usual_tokita,
)
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import TODAY, _now, _press_at, _say_at, _set_state_at, _state
from tests.test_line_shorten_real_db import _block, _booked

_MINUTES_QUESTION = "何分をご希望"
_UNSURE = {"intent": "other", "has_reservation_intent": False, "attendance": "unsure"}


def _read(intent: str = "new", day=None, *, minutes: int | None = 60, who: str = "時田", **extra) -> dict:
    """本物の AI の読み取りの形。前回・いつもの のメニューと分数を、本人が言っていなくても入れてくる。"""
    return {
        "intent": intent, "has_reservation_intent": True, "menu_hint": "マッスルセラピー", "practitioner": who,
        "date": day.isoformat() if day else None, "time": None, "duration_minutes": minutes,
        "constraints": ["ref_practitioner:previous", "duration:60"], "polarity": "affirmative", **extra,
    }


# ─── 候補を見たあとで、別の先生を名指しし直す ───


@pytest.mark.asyncio
async def test_naming_another_practitioner_after_the_first_named_one_searches_again():
    """「上田先生で」→ 上田の候補 →「やっぱり時田先生がいいです」：上田の候補を出し直さず、時田の空きを案内する。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_day(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日、上田先生で60分お願いします",
            _read(day=DAY, who="上田", constraints=["duration:60"]),
        )
        if "お探ししてよろしいですか" in _text(sent):
            await _press_at(sessions, uid, _now(10, 15), sent, "はい")
        first = _shown(await _state(sessions, uid))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "やっぱり時田先生がいいです",
            _read(
                confidence="high", current_date=TODAY.isoformat(), current_time="10:15", date_inherited=True,
                time_inherited=False, missing_fields=["date", "time"],
                constraints=["ref_practitioner:previous", "duration:60", f"current_date:{TODAY}", "current_time:10:15"],
            ),
        )
        state = await _state(sessions, uid)
        picked, _ = await _press_at(
            sessions, uid, _now(10, 17), sent, next(b["label"] for b in _buttons(sent) if "15:40" in b["label"])
        )
        await _press_at(sessions, uid, _now(10, 18), picked, "はい")
        booked = _booked(await _reservations(sessions, patient_id), DAY)

    assert first and all(who == "上田" for _start, who, _minutes in first), first
    assert _shown(state) == [("14:40", "時田", 20), ("15:40", "時田", 20)], (_text(sent), _shown(state))
    assert "上田" not in _text(sent), _text(sent)
    assert booked == ["15:40-16:00"]


@pytest.mark.asyncio
async def test_naming_another_practitioner_after_short_openings_searches_again():
    """逆向き：「時田先生で」→ 時田の20分の候補 →「やっぱり上田先生で」：上田の60分を案内する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_day(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします", _read(day=DAY, constraints=["duration:60"])
        )
        if "お探ししてよろしいですか" in _text(sent):
            await _press_at(sessions, uid, _now(10, 15), sent, "はい")
        first = _shown(await _state(sessions, uid))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "やっぱり上田先生でお願いします", _read(who="上田", date_inherited=True)
        )
        state = await _state(sessions, uid)

    assert first == [("14:40", "時田", 20), ("15:40", "時田", 20)], first
    shown = _shown(state)
    assert shown and all((who, minutes) == ("上田", 60) for _start, who, minutes in shown), (_text(sent), shown)


# ─── 「間に合わないよ」のあとの「やっぱ明日にして」 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("while_the_usual_is_asked", [True, False])
async def test_tomorrow_after_being_asked_about_not_in_time_is_taken_as_the_new_day(while_the_usual_is_asked):
    """「間に合わないよ」→「お時間を変更しますか？」→「やっぱ明日にして」：言われた日を受け取り、明日の空きを案内する。

    空きを数えないまま、AI の文が「明日は終日ご予約が埋まっております」と答えていた（うその案内）。
    """
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_day(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 43), "今日このあとお願いします",
            _read(constraints=["after:10:43", "duration:60"]),
        )
        assert "お探ししてよろしいですか" in _text(sent), _text(sent)
        if not while_the_usual_is_asked:
            await _press_at(sessions, uid, _now(10, 43), sent, "はい")
        asked, _ = await _say_at(sessions, uid, _now(10, 45), "間に合わないよ", _UNSURE)
        assert "変更" in _text(asked), _text(asked)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 46), "やっぱ明日にして", _read("change", DAY, attendance=None)
        )
        if "お探ししてよろしいですか" in _text(sent):
            sent, _ = await _press_at(sessions, uid, _now(10, 46), sent, "はい")
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _shown(state)[:2] == [("14:40", "時田", 20), ("15:40", "時田", 20)], (text, _shown(state))
    assert "11:00" not in text, f"患者さんが言っていない時刻を引きずらない: {text}"


@pytest.mark.asyncio
async def test_yes_to_changing_the_time_without_a_day_asks_for_the_day_and_time():
    """「お時間を変更しますか？」に「はい」だけ：空きの話をせずに、ご希望の日時を聞く。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_day(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 43), "今日このあとお願いします", _read(constraints=["after:10:43", "duration:60"])
        )
        await _press_at(sessions, uid, _now(10, 43), sent, "はい")
        await _say_at(sessions, uid, _now(10, 45), "間に合わないよ", _UNSURE)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 46), "変更したいです", {"intent": "change", "polarity": "affirmative"}
        )

    assert "日時" in _text(sent), _text(sent)
    assert "埋まって" not in _text(sent) and "空き" not in _text(sent), _text(sent)


# ─── ［いつもの内容］の確認の途中の「何分なら」 ───


@pytest.mark.asyncio
async def test_how_long_is_answered_while_the_usual_contents_are_being_confirmed():
    """［いつもの内容］の確認の途中の「何分なら空いてますか？」：同じ確認を出し直さずに、空きから答える。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _usual_tokita(sessions, ids)
        await _busy_day(sessions, ids)
        usual, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日、時田先生で60分お願いします",
            _read(day=DAY, constraints=["duration:60", "ref_practitioner:previous"]),
        )
        assert "お探ししてよろしいですか" in _text(usual), _text(usual)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "何分なら空いてますか？",
            _read(
                polarity="none", date_inherited=True,
                constraints=["ref_practitioner:previous", "duration:60", f"current_date:{TODAY}", "current_time:10:15"],
            ),
        )
        state = await _state(sessions, uid)
        picked, _ = await _press_at(sessions, uid, _now(10, 17), sent, _buttons(sent)[0]["label"])
        await _press_at(sessions, uid, _now(10, 18), picked, "はい")
        booked = _booked(await _reservations(sessions, patient_id), DAY)

    text = _text(sent)
    assert _shown(state)[:2] == [("14:40", "時田", 20), ("15:40", "時田", 20)], (text, _shown(state))
    assert "お探ししてよろしいですか" not in text, f"同じ質問を繰り返さない: {text}"
    assert booked == ["14:40-15:00"], _text(picked)


@pytest.mark.asyncio
async def test_how_long_before_any_day_is_said_does_not_talk_about_openings():
    """日がまだ決まっていなければ、答えられる空きが無い。数えていない空きの話はしない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _usual_tokita(sessions, ids)
        await _say_at(sessions, uid, _now(10, 15), "予約お願いします", {"intent": "new"})
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "何分なら空いてますか？", _read(polarity="none"))
        state = await _state(sessions, uid)

    assert not _offered(state), _text(sent)
    assert "空きがございません" not in _text(sent) and "埋まって" not in _text(sent), _text(sent)


# ─── 手続きの外の「延長できますか」 ───

_EXTENSION_MENU = {"menu_hint": "保険延長", "duration_minutes": None, "constraints": ["ref_practitioner:previous", "duration:20"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, parse",
    [
        ("明日の予約、延長できますか？", _read(day=DAY, **_EXTENSION_MENU)),
        ("明日の予約、延長できますか？", {"intent": "question", "date": DAY.isoformat()}),
        ("明日の施術時間って延ばせる？", _read(day=DAY, polarity="none")),
        ("明日の予約を延長したいです", _read("change", DAY, **_EXTENSION_MENU)),
        ("施術時間を延ばせますか？", {"intent": "other"}),
        ("予約の時間を延長したいです", {"intent": "change", "has_reservation_intent": True}),
    ],
)
async def test_extending_is_about_the_booking_already_made(words, parse):
    """今ある予約（10:00から20分）の施術時間の話。保険延長の新しい予約にしない・2件目の予約を作らない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, own, _menus = await _ready(sessions, ids, day=DAY, start="10:00", minutes=20)
        await _set_state_at(sessions, uid, _now(10, 14), "idle", {})
        await _block(sessions, ids["tokita"], DAY, "10:50", "21:00")
        sent, _ = await _say_at(sessions, uid, _now(10, 15), words, parse)
        chosen, _ = await _say_at(
            sessions, uid, _now(10, 16), "40分で", {"intent": "new", "duration_minutes": 40, "constraints": ["duration:40"]}
        )
        await _press_at(sessions, uid, _now(10, 17), chosen, "はい")
        moved = _span(await _get(sessions, own))
        count = len(await _reservations(sessions, patient_id))

    text = _text(sent)
    assert "保険延長" not in text, text
    assert "10:00〜" in text and "50分まで" in text and _MINUTES_QUESTION in text, text
    assert moved == (f"{DAY:%m-%d} 10:00", "10:40"), _text(chosen)
    assert count == 1, "2件目の予約を作らない"


@pytest.mark.asyncio
async def test_extending_when_nothing_is_longer_says_so():
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, day=DAY, start="10:00", minutes=20)
        await _set_state_at(sessions, uid, _now(10, 14), "idle", {})
        await _busy_tokita(sessions, ids, DAY, ("10:00", "10:20"))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の予約、延長できますか？", _read(day=DAY, **_EXTENSION_MENU)
        )
        kept = _span(await _get(sessions, own))

    text = _text(sent)
    assert "20分より長く" in text, text
    assert kept == (f"{DAY:%m-%d} 10:00", "10:20")


@pytest.mark.parametrize(
    "hint, words, said",
    [
        ("保険延長", "明日の予約、延長できますか？", False),
        ("保険延長", "30分延長したいです", False),
        ("保険延長", "保険延長でお願いします", True),
        ("保険延長", "保険で40分お願いします", True),
        ("産後骨盤矯正", "産後のケアをお願いします", True),
        ("マッスルセラピー", "40分でお願いしたい", False),
    ],
)
def test_the_word_for_extending_is_not_the_name_of_a_menu(hint, words, said):
    assert line_api._menu_hint_said(hint, words) is said


@pytest.mark.parametrize(
    "words, own",
    [
        ("明日の予約、延長できますか？", True),
        ("施術時間を延ばしたいです", True),
        ("明日の施術時間って延ばせる？", True),
        ("明日の予約の延長なんですが", True),
        ("延長なしで大丈夫です", False),
        ("延長しなくていいです", False),
        ("延長料金はいくらですか？", False),
        ("診療時間の延長はありますか？", False),
        ("保険延長でお願いします", False),
    ],
)
def test_words_that_extend_the_booking_already_made(words, own):
    assert line_api._extends_own_booking(words) is own


# ─── 別の日へ早める・同じ日でもっと早く ───


@pytest.mark.asyncio
async def test_moving_up_to_another_day_searches_the_day_that_was_said():
    """12/24 の予約がある人の「明日に早められませんか？」：12/24 の早い時間ではなく、明日の空きを案内する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, day=NEXT_DAY, start="10:00", minutes=60)
        await _set_state_at(sessions, uid, _now(10, 14), "idle", {})
        await _busy_tokita(sessions, ids, DAY, ("14:40", "15:00"), ("15:40", "16:00"))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "12/24の予約、明日に早められませんか？",
            _read(
                "change", DAY, current_date=NEXT_DAY.isoformat(),
                constraints=["earlier", "ref_practitioner:previous", "duration:60", f"current_date:{NEXT_DAY}"],
            ),
        )
        state = await _state(sessions, uid)
        picked, _ = await _press_at(
            sessions, uid, _now(10, 16), sent, next(b["label"] for b in _buttons(sent) if "14:40" in b["label"])
        )
        await _press_at(sessions, uid, _now(10, 17), picked, "はい")
        moved = _span(await _get(sessions, own))

    assert _shown(state)[:2] == [("14:40", "時田", 20), ("15:40", "時田", 20)], (_text(sent), _shown(state))
    assert moved == (f"{DAY:%m-%d} 14:40", "15:00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, constraint, answer", [("もっと早い時間にできますか？", "earlier", "早い"), ("もっと遅い時間にできますか？", "later", "遅い")]
)
async def test_the_same_place_made_shorter_is_neither_earlier_nor_later(words, constraint, answer):
    """今の予約（10:00から60分）の枠のほかに空きが無い日。同じ枠を55分に縮めたものを「もっと早い（遅い）」と案内しない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, day=DAY, start="10:00", minutes=60)
        await _set_state_at(sessions, uid, _now(10, 14), "idle", {})
        await _busy_tokita(sessions, ids, DAY, ("10:00", "11:00"))
        await _block(sessions, ids["ueda"], DAY, "09:00", "21:00")
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), words, {"intent": "change", "has_reservation_intent": True, "constraints": [constraint]}
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "55分" not in text and not _offered(state), text
    assert f"今のご予約より{answer}お時間は空きがございません" in text, text


@pytest.mark.asyncio
async def test_a_short_opening_that_really_is_earlier_is_offered():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _own, _menus = await _ready(sessions, ids, day=DAY, start="14:00", minutes=60)
        await _set_state_at(sessions, uid, _now(10, 14), "idle", {})
        await _busy_tokita(sessions, ids, DAY, ("11:00", "11:30"), ("14:00", "15:00"))
        await _block(sessions, ids["ueda"], DAY, "09:00", "21:00")
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "もっと早い時間にできますか？",
            {"intent": "change", "has_reservation_intent": True, "constraints": ["earlier"]},
        )

    text = _text(sent)
    assert "11:00〜" in text and "30分" in text and "14:00〜14:55" not in text, text


# ─── 「施術時間を変更したい」には、何分かを聞く ───


@pytest.mark.asyncio
@pytest.mark.parametrize("asked_first", [False, True], ids=["手続きの外", "どこを変えるかを聞いたあと"])
@pytest.mark.parametrize(
    "words, parse",
    [
        (
            "空いてる時間あるか聞いてるんだけど",
            _read(
                polarity="none",
                constraints=["ref_practitioner:previous", "duration:60", f"current_date:{TODAY}", "current_time:10:15"],
            ),
        ),
        ("できるだけ！", _read(constraints=["ref_practitioner:previous", "duration:60", "asap"])),
    ],
)
async def test_wanting_another_length_is_asked_how_many_minutes_and_then_answered(words, parse, asked_first):
    """「施術時間を変更したい」：どこを変えるかはもう言っている。何分かを聞き、次の「できるだけ！」に空きから答える。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _ready(sessions, ids, day=DAY, start="15:00", minutes=20)
        await _set_state_at(sessions, uid, _now(10, 14), "idle", {})
        await _busy_tokita(sessions, ids, DAY, ("15:00", "15:50"))
        if asked_first:
            what, _ = await _say_at(sessions, uid, _now(10, 14), "予約を変更したいです", {"intent": "change"})
            assert "どのようにご変更" in _text(what), _text(what)
        asked, _ = await _say_at(
            sessions, uid, _now(10, 15), "予約の施術時間を変更したいです",
            {
                "intent": "change", "has_reservation_intent": True, "practitioner": "時田",
                "constraints": ["ref_practitioner:previous"], "polarity": "none",
            },
        )
        sent, _ = await _say_at(sessions, uid, _now(10, 16), words, parse)
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        moved = _span(await _get(sessions, own))

    assert _MINUTES_QUESTION in _text(asked), _text(asked)
    assert "15:00〜" in _text(sent) and "50分" in _text(sent), _text(sent)
    assert moved == (f"{DAY:%m-%d} 15:00", "15:50"), _text(sent)


@pytest.mark.parametrize(
    "words, only_length",
    [
        ("予約の施術時間を変更したいです", True),
        ("施術時間を変えたい", True),
        ("施術時間の変更をお願いします", True),
        ("施術時間は変えずに日時を変更したい", False),
        ("施術時間を変えないで、日にちだけ変更したいです", False),
        ("施術時間と日時を変更したい", False),
        ("施術時間と担当の変更", False),
        ("予約の時間を変更したいです", False),
        ("予約を変更したいです", False),
    ],
)
def test_words_that_only_ask_for_another_length(words, only_length):
    assert line_api._wants_another_length(words) is only_length


@pytest.mark.parametrize(
    "words, minutes",
    [
        ("空いてる時間あるか聞いてるんだけど", None),
        ("明日の施術時間って延ばせる？", None),
        ("もう少し長い時間にしたい", None),
        ("四十分に変えたいです", 40),
        ("一時間にしたい", 60),
    ],
)
def test_minutes_the_reading_filled_in_are_not_what_the_patient_said(words, minutes):
    """「時間」という言葉があるだけでは、AI が前回から補った分数を本人の希望にしない。"""
    assert line_api._stated_change_minutes(words, {"duration_minutes": minutes or 60}) == minutes
