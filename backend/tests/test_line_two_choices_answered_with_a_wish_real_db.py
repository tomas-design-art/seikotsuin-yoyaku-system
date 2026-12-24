"""LINE自動予約：［新しく予約する］［予約を変更する］の2択が出ている最中に、日時・担当・メニュー・施術時間を文字で言われたとき。

決めごと（オーナーの判断・正解 Q13。正誤表 P08 の A06〜A09・A14・A20・A22・A47・A60・A87・A94）：
  - 2つのボタンを出し直さず、覚えていた内容に言われた内容を足して（同じ種類は新しいほう）、新しい予約として進める。
    足りない所だけを聞く。今ある予約は動かさない
  - 「変更」「動かして」と書いてあれば、今ある予約の変更として進める（A17・A49・A65）
  - 2つのボタンを出し直すのは、上限より長い施術時間（A16）・「誰でもいい」だけ（A71）・質問への答えのあと（Q27）・
    意味の分からない文（I1）のときだけ

受け口 /webhook から通し、本物の PostgreSQL で「はい」まで進めて、予約表が言われたとおりかまで見る。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.services.party_request import ONE_PERSON_NOTE
from app.utils.datetime_jst import now_jst
from tests.test_line_change_buttons_real_db import ENTRY_CHOICES
from tests.test_line_change_cancel_real_db import _day
from tests.test_line_non_text_events_real_db import ROUTES, _saved
from tests.test_line_outside_talk_two_choices_real_db import (
    CHANGE,
    NEW,
    _asked_two_choices,
    _booked,
    _forget_recent_messages,  # noqa: F401  前のテストの文を、まとめ・重複の見張りに残さない
    _held,
    _labels,
    _md,
    _newcomer,
    _opened,
    _press,
    _say,
    _text,
    _until_done,
)


def _added() -> list[tuple]:
    """（最初の希望, 言い足し, 読み取り, 聞かれたことへの答え, 増える予約の 日・開始・分・担当）。最初の希望は 9日後の15時（時田・60分）など。"""
    day, other = _day(9), _day(10)
    iso, later = day.isoformat(), other.isoformat()
    at, tell_day = "日付と時刻お願い", (f"{_md(day)}でお願いします", {"date": iso})
    tell_when = (f"{_md(day)}の15時で", {"date": iso, "time": "15:00"})
    return [
        (at, "やっぱり16時で", {"time": "16:00"}, [], (iso, "16:00", 60, "tokita")),
        (at, "16時にして", {"time": "16:00"}, [], (iso, "16:00", 60, "tokita")),
        (at, "いいえ、17時で", {"time": "17:00", "polarity": "negative"}, [], (iso, "17:00", 60, "tokita")),
        (at, f"{_md(other)}で", {"date": later}, [], (later, "15:00", 60, "tokita")),
        (at, f"{_md(other)}の16時でお願いします", {"date": later, "time": "16:00"}, [], (later, "16:00", 60, "tokita")),
        (at, "上田先生で40分", {"practitioner": "上田", "duration_minutes": 40}, [], (iso, "15:00", 40, "ueda")),
        (at, "40分で", {"duration_minutes": 40}, [], (iso, "15:00", 40, "tokita")),
        (at, "マッスルセラピーで", {"menu_name": "マッスルセラピー"}, [], (iso, "15:00", 60, "tokita")),
        ("日付だけ", "15時で", {"time": "15:00"}, [], (iso, "15:00", 60, "tokita")),
        ("時刻だけ", "上田先生でお願いします", {"practitioner": "上田"}, [tell_day], (iso, "14:30", 60, "ueda")),
        ("担当", tell_when[0], tell_when[1], [], (iso, "15:00", 60, "ueda")),
        ("分数", tell_when[0], tell_when[1], [], (iso, "15:00", 40, "tokita")),
        ("分数", "上田先生で", {"practitioner": "上田"}, [tell_when], (iso, "15:00", 40, "ueda")),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["new", "change", "unknown"])
async def test_a_wish_said_at_the_choices_goes_on_as_a_new_booking(intent):
    """言い足し・言い直しは、覚えた内容に足して新しい予約として進む。AI が変更と読んでも同じ（正解 Q13・A06〜A09・A20・A94）。"""
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        for i, (first, text, parse, answers, want) in enumerate(_added()):
            route = ROUTES[i % len(ROUTES)]
            uid, pid = await _newcomer(sessions, ids, menus, 1)
            await _asked_two_choices(sessions, ids, uid, pid, first, route=route)
            sent = await _say(sessions, uid, text, {**parse, "intent": intent}, route)
            where = f"{first} → {text}（{intent}・{route}）"
            if {NEW, CHANGE} & set(_labels(sent)):
                wrong.append(f"{where}：2つのボタンを出し直した {_text(sent)!r}")
                continue
            if await _booked(sessions, pid) != _held(ids, 1):
                wrong.append(f"{where}：「はい」の前に予約が動いた")
            seen = await _until_done(sessions, uid, sent, {}, answers, route)
            expected = sorted([*_held(ids, 1), (*want[:3], ids[want[3]])])
            if await _booked(sessions, pid) != expected:
                wrong.append(f"{where}：{await _booked(sessions, pid)} {seen}")
    assert not wrong, "\n".join(wrong)


@pytest.mark.asyncio
async def test_only_what_is_missing_is_asked_next():
    """時刻だけの2択に担当を足されたら、日付だけを聞く。今日とも今ある予約の日とも決めつけず、メニューも聞かない（正解 Q13・A07・A20）。"""
    today, held = f"{_md(now_jst().date())}(", f"{_md(_day(5))}("
    async with _opened() as (sessions, ids, menus):
        for text, parse in [("上田先生でお願いします", {"practitioner": "上田"}), ("やっぱり16時で", {"time": "16:00"})]:
            uid, pid = await _newcomer(sessions, ids, menus, 1)
            await _asked_two_choices(sessions, ids, uid, pid, "時刻だけ")
            sent = await _say(sessions, uid, text, {**parse, "intent": "new", "date": now_jst().date().isoformat()})
            for _ in range(2):  # いつもの登録者には、いつもの の確認が先に来ることがある（正解 C2）
                assert today not in _text(sent) and held not in _text(sent), sent
                assert not any(label in ("保険診療", "自費診療") for label in _labels(sent)), sent
                if "はい" not in _labels(sent):
                    break
                assert "いつもの" in _text(sent), sent
                sent = await _press(sessions, uid, sent, "はい")
            assert any(word in _text(sent) for word in ("日にち", "日付", "日時", "希望日", "何日", "いつ")), sent
            assert await _booked(sessions, pid) == _held(ids, 1)


@pytest.mark.asyncio
async def test_other_kinds_of_wishes_do_not_bring_the_choices_back():
    """時間帯・範囲・今すぐ・短くてもよい・メニューの種類・人数つき・料金つきも、2つのボタンを出し直さない（A14・A22・A47・A50・A63・A95〜A97）。"""
    day, today = _day(9), now_jst().date().isoformat()
    talk = [
        ("午後でお願いします", {"constraints": ["window:12:00-18:00"]}, None),
        ("18時以降で", {"constraints": ["after:18:00"]}, None),
        ("このあとすぐで", {"date": today, "constraints": ["asap"]}, None),
        ("短くてもいいです", {"constraints": ["duration_flexible"]}, None),
        ("自費でお願いします", {}, None),
        ("16時で2人でお願いします", {"time": "16:00"}, ONE_PERSON_NOTE),
        ("16時でお願いします。あと、料金もいくらですか？", {"time": "16:00"}, "料金"),
        (f"{_md(day)}の16時お願いできますか", {"date": day.isoformat(), "time": "16:00"}, "16:00"),
    ]
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        for first in ("時刻だけ", "日付と時刻お願い"):
            for text, parse, shown in talk:
                uid, pid = await _newcomer(sessions, ids, menus, 1)
                await _asked_two_choices(sessions, ids, uid, pid, first)
                sent = await _say(sessions, uid, text, {**parse, "intent": "new"})
                saved = await _saved(sessions, uid)
                mode = str(saved["mode"])
                if {NEW, CHANGE} & set(_labels(sent)) or "autopilot_change" in mode or "お電話ください" in _text(sent):
                    wrong.append(f"{first} → {text} → {mode} {_labels(sent)} {_text(sent)!r}")
                # いつもの の確認（C2）が先の間は、時刻は文に出ない。覚えていることを見る
                if shown and shown not in _text(sent) and not ("いつもの" in _text(sent) and shown in str(saved["draft"])):
                    wrong.append(f"{first} → {text}：「{shown}」が無い {_text(sent)!r}")
                if _text(sent).count("料金") > 0 and shown != "料金":
                    wrong.append(f"{first} → {text}：料金の案内が付いた {_text(sent)!r}")
                assert await _booked(sessions, pid) == _held(ids, 1)
    assert not wrong, "\n".join(wrong)


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["change", "new"])
@pytest.mark.parametrize("opened", ["覚えた2択", "メニューの2択"])
async def test_words_of_moving_change_the_booking(opened, intent):
    """「16時に変更で」「17時に動かして」は、今ある予約の変更（正解 Q13・A17・A49）。AI が新しい予約と読んでも同じ。"""
    held_day = _day(5).isoformat()
    async with _opened() as (sessions, ids, menus):
        for text, parse, want in [
            ("16時に変更で", {"time": "16:00"}, (held_day, "16:00")),
            ("17時に動かして", {"time": "17:00"}, (held_day, "17:00")),
            (f"{_md(_day(9))}の17時に動かしてください", {"date": _day(9).isoformat(), "time": "17:00"}, (_day(9).isoformat(), "17:00")),
        ]:
            uid, pid = await _newcomer(sessions, ids, menus, 1)
            if opened == "覚えた2択":
                await _asked_two_choices(sessions, ids, uid, pid, "担当")
            else:
                sent = await _say(sessions, uid, "予約/変更", {})
                assert _labels(sent) == ENTRY_CHOICES, sent
            sent = await _say(sessions, uid, text, {**parse, "intent": intent})
            assert _labels(sent) == ["はい", "いいえ"] and "変更" in _text(sent), f"{text}（{intent}）→ {_labels(sent)} {_text(sent)}"
            await _until_done(sessions, uid, sent, {})
            who = ids["ueda"] if opened == "覚えた2択" else ids["tokita"]
            assert await _booked(sessions, pid) == [(*want, 60, who)], text


@pytest.mark.asyncio
async def test_moving_a_body_part_is_not_a_change():
    """「首を動かすと痛い」「体を動かせるように」は、予約を動かす話ではない（A49 と取り違えない）。"""
    from app.api import line as line_module

    for text in ["首を動かすと痛いです", "体が動かせないので14時半でお願いします", "3日前から肩が動かしにくいです", "15時に、動かしやすくなるようお願いします"]:
        assert not line_module._wants_change_in_words(text), text
    for text in ["17時に動かして", "1/2に動かせますか", "予約を動かしたいです", "15時へ動かしてほしい", "明日に動かしてください", "来週の金曜日に動かしたい"]:
        assert line_module._wants_change_in_words(text), text


@pytest.mark.asyncio
async def test_only_these_bring_the_choices_back():
    """2つのボタンを出し直すのは、上限より長い施術時間・「誰でもいい」だけ・意味の分からない文（A16・A71・I1）。伝えることは伝える。"""
    async with _opened() as (sessions, ids, menus):
        for text, parse, shown in [
            ("3時間お願いします", {"duration_minutes": 180}, ["分"]),
            ("2時間半で上田先生", {"duration_minutes": 150, "practitioner": "上田"}, ["分", "上田"]),
            ("誰でもいいです", {}, []),
            ("あれをこう", {"intent": "other", "has_reservation_intent": False}, []),
        ]:
            uid, pid = await _newcomer(sessions, ids, menus, 1)
            await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻お願い")
            sent = await _say(sessions, uid, text, {"intent": "new", **parse})
            assert _labels(sent) == ENTRY_CHOICES, f"{text} → {_labels(sent)} {_text(sent)}"
            assert all(word in _text(sent) for word in ["15:00", *shown]), sent
            assert await _booked(sessions, pid) == _held(ids, 1)


@pytest.mark.asyncio
async def test_the_first_day_said_at_the_choices_is_confirmed_then_booked():
    """「1日の午後で」は何月の1日かを確かめ、「はい」のあとは2択に戻さず新しい予約として進む（正解 E2・A68・Q13）。"""
    today = now_jst().date()
    first = (today.replace(day=1) + timedelta(days=32)).replace(day=1) if today.day > 1 else today
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _asked_two_choices(sessions, ids, uid, pid, "担当")
        sent = await _say(sessions, uid, "1日の午後で", {"intent": "new", "date": first.isoformat()})
        assert _labels(sent) == ["はい", "いいえ"] and _md(first) in _text(sent) and "のことでしょうか" in _text(sent), sent
        sent = await _press(sessions, uid, sent, "はい")
        saved = await _saved(sessions, uid)
        assert not {NEW, CHANGE} & set(_labels(sent)) and "autopilot_change" not in str(saved["mode"]), sent
        assert saved["draft"].get("date") == first.isoformat(), saved
        saved = str(saved["draft"])
        assert "上田" in saved or "上田" in _text(sent), "先に言った担当を忘れた"
        assert await _booked(sessions, pid) == _held(ids, 1)
