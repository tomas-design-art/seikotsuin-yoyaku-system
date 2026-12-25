"""LINE自動予約：これからの予約がある人が、会話の外で日時・時間帯・施術時間・担当だけを言ったとき（正解 Q19・Q21・F11・原則2・IN03）。

決めごと（オーナーの判断 2026-12-16・2026-12-19）：
  - 新しい予約とも、今ある予約の変更とも書いていなければ、言われた内容を覚えたまま［新しく予約する］［予約を変更する］で聞く。
    答えるまで、確認も候補も出さず、予約も動かさない。AI の intent がどちらでも同じ
  - 新しい予約を指す言葉・変更を指す言葉・空きをたずねる文には、2択を挟まない（手間を増やさない）
  - これからの予約が無い人には出さない。新しい予約・変更の途中にも出さない（Q21・Q41）
  - 答えのあとは、覚えた内容を聞き直さない。変更は、予約が1件ならその予約、2件以上なら一覧で選んでもらう（X1）

受け口 /webhook から通し、本物の PostgreSQL で、2択のあと「はい」まで進めて予約表が言われたとおりかまで見る。
"""
from __future__ import annotations

import functools
import time
from contextlib import ExitStack, asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from app.api import line as line_module
from app.models.line_user_state import LineUserState
from app.models.patient import Patient
from app.models.reservation import Reservation
from app.services import line_debounce
from app.services.party_request import ONE_PERSON_NOTE
from app.utils.datetime_jst import JST, now_jst
from tests.test_line_change_buttons_real_db import ENTRY_CHOICES, _reserve, _setup
from tests.test_line_change_cancel_real_db import _BASE_PARSE, _buttons, _day, clinic
from tests.test_line_non_text_events_real_db import ROUTES, _age_conversation, _all, _event, _receive, _saved

NEW, CHANGE = ENTRY_CHOICES


@pytest.fixture(autouse=True)
def _forget_recent_messages():
    line_debounce._RECENT_MESSAGES.clear()
    line_debounce._RECENT_EVENT_IDS.clear()
    line_debounce._DEBOUNCE_BUFFER.clear()
    yield
    line_debounce._RECENT_MESSAGES.clear()
    line_debounce._RECENT_EVENT_IDS.clear()
    line_debounce._DEBOUNCE_BUFFER.clear()


def _md(day) -> str:
    return f"{day.month}/{day.day}"


def _wish(name: str) -> tuple[str, dict, list[str]]:
    """言い方 →（本文, AI の読み取り, 2択の文に入っているべき言葉）。日付は「9日後」。"""
    day, iso, today = _day(9), _day(9).isoformat(), now_jst().date().isoformat()
    tomorrow = _day(1)
    return {
        "日付だけ": (f"{_md(day)}で", {"date": iso}, [_md(day)]),
        "日付お願い": (f"{_md(day)}でお願いします", {"date": iso}, [_md(day)]),
        # AI は、言っていない日付に今日を入れてくることがある。2択の文に今日を書かない（正解 Q19・E4）
        "時刻だけ": ("14時半でお願いします", {"date": today, "time": "14:30"}, ["14:30"]),
        "日付と時刻": (f"{_md(day)}の15時", {"date": iso, "time": "15:00"}, [_md(day), "15:00"]),
        "日付と時刻お願い": (f"{_md(day)}の15時でお願いします", {"date": iso, "time": "15:00"}, [_md(day), "15:00"]),
        "明日の時刻": ("明日の15時", {"date": tomorrow.isoformat(), "time": "15:00"}, [_md(tomorrow), "15:00"]),
        "時間帯": (f"{_md(day)}の午後", {"date": iso, "constraints": ["window:12:00-18:00"]}, [_md(day), "午後"]),
        "行きたい": ("夕方5時くらいに行きたいです", {"time": "17:00"}, ["17:00"]),
        "日時に行きたい": (f"{_md(day)}の15時に行きたいです", {"date": iso, "time": "15:00"}, [_md(day), "15:00"]),
        "伺います": (f"{_md(day)}の15時に伺います", {"date": iso, "time": "15:00"}, [_md(day), "15:00"]),
        "分数": ("40分でお願いします", {"duration_minutes": 40}, ["40分"]),
        "分数の聞き方": ("30分でもいいですか？", {"duration_minutes": 30}, ["30分"]),
        "担当": ("上田先生で", {"practitioner": "上田"}, ["上田"]),
        "担当がいい": ("上田先生がいいです", {"practitioner": "上田"}, ["上田"]),
        "全部": (
            f"{_md(day)}の15時から上田先生で40分、マッスルセラピー",
            {"date": iso, "time": "15:00", "duration_minutes": 40, "practitioner": "上田", "menu_name": "マッスルセラピー"},
            [_md(day), "15:00", "40分", "上田"],
        ),
        "2人": (f"{_md(day)}の15時、2人で", {"date": iso, "time": "15:00"}, [_md(day), "15:00"]),
        "範囲": ("18時以降で", {"constraints": ["after:18:00"]}, []),
        "曜日以外": ("水曜以外ならいつでも", {"constraints": ["exclude_weekday:wed"]}, []),
        "誰でも": ("誰でもいいです", {}, []),
        "前回と同じ先生": ("前回と同じ先生で", {"constraints": ["ref_practitioner:previous"]}, []),
        "このあとすぐ": ("このあとすぐ行けますか", {"date": today, "constraints": ["asap"]}, []),
        "短くても": ("短くてもいいです", {"constraints": ["duration_flexible"]}, []),
        "中国語": ("明天下午两点可以吗", {"date": tomorrow.isoformat(), "time": "14:00"}, [_md(tomorrow), "14:00"]),
        "自費で": ("自費でお願いします", {}, ["自費"]),
        "メニュー": ("マッスルセラピーで", {"menu_name": "マッスルセラピー"}, ["マッスルセラピー"]),
        # 「変更」「予約の」の言葉が無い分数だけの文は、分数の希望（A59・IN15。A97 も同じ入口）
        "分数にして": ("60分にして", {"duration_minutes": 60}, ["60分"]),
        "施術時間を分数に": ("施術時間を30分にしてほしいです", {"duration_minutes": 30}, ["30分"]),
        "短くして": ("施術時間を短くしてもらえませんか？", {"constraints": ["duration_flexible"]}, []),
        "前回と同じ長さ": ("前回と同じ施術時間で", {}, []),
        "頼む聞き方": (f"{_md(day)}の15時お願いできますか", {"date": iso, "time": "15:00"}, [_md(day), "15:00"]),
        "土日は無理": ("土日は無理です", {"constraints": ["exclude_weekday:sat", "exclude_weekday:sun"]}, []),
    }[name]


WISHES = [
    "日付だけ", "日付お願い", "時刻だけ", "日付と時刻", "日付と時刻お願い", "明日の時刻", "時間帯", "行きたい", "日時に行きたい",
    "伺います", "分数", "分数の聞き方", "担当", "担当がいい", "全部", "2人", "範囲", "曜日以外", "誰でも", "前回と同じ先生",
    "このあとすぐ", "短くても", "中国語", "自費で", "メニュー", "分数にして", "施術時間を分数に", "短くして", "前回と同じ長さ",
    "頼む聞き方", "土日は無理",
]


# ─── 会話を通す道具 ───


@asynccontextmanager
async def _opened():
    from httpx._transports import default as transport

    once = functools.cache(transport.create_ssl_context)
    with patch.object(transport, "create_ssl_context", new=once):
        async with clinic() as (sessions, ids):
            yield sessions, ids, await _setup(sessions)


async def _newcomer(sessions, ids, menus, count: int) -> tuple[str, int]:
    """いつもの内容（マッスルセラピー60分・時田）がある人。予約は count 件（5日後 13:00 時田／12日後 11:00 上田）。"""
    uid = f"U-{uuid4().hex}"
    async with sessions() as db:
        await db.execute(update(Reservation).values(status="CANCELLED"))
        patient = Patient(
            name="記録 太郎", line_id=uid, line_autopilot_enabled=True, default_menu_id=menus["muscle"],
            default_duration=60, preferred_practitioner_id=ids["tokita"],
        )
        db.add(patient)
        await db.commit()
        pid = patient.id
    if count >= 1:
        await _reserve(sessions, pid, ids["tokita"], _day(5), "13:00", 60, menus["muscle"], menus["self_pay_color"])
    if count >= 2:
        await _reserve(sessions, pid, ids["ueda"], _day(12), "11:00", 60, menus["muscle"], menus["self_pay_color"])
    return uid, pid


async def _flow(sessions, events, parse, route) -> list[dict]:
    async def fake(*_args, **_kwargs):
        return {**_BASE_PARSE, **parse}

    line_debounce._RECENT_MESSAGES.clear()
    line_debounce._DEBOUNCE_BUFFER.clear()
    with ExitStack() as stack:
        stack.enter_context(patch("app.api.line.parse_line_message", new=fake))
        stack.enter_context(patch("app.api.line._get_line_display_name", new=AsyncMock(return_value="記録 太郎")))
        return _all(await _receive(sessions, events, route))


async def _say(sessions, uid, text, parse=None, route="legacy") -> list[dict]:
    return await _flow(sessions, [_event(uid, "text", text=text)], parse or {}, route)


def _tap_event(uid: str, data: str) -> dict:
    return {
        "type": "postback",
        "webhookEventId": f"ev-{uuid4().hex}",
        "replyToken": f"r-{uuid4().hex}",
        "timestamp": int(time.time() * 1000),
        "source": {"type": "user", "userId": uid},
        "postback": {"data": data},
    }


async def _press(sessions, uid, last, label, route="legacy", parse=None) -> list[dict]:
    """今の画面のボタンを押す。AI の読み取りは、押しただけでは変わらないので、言った内容のまま（parse）で流す。"""
    data = next((b["data"] for b in _buttons(last) if label in b["label"]), None)
    assert data, f"［{label}］が無い: {_labels(last)} {_text(last)}"
    return await _flow(sessions, [_tap_event(uid, data)], parse or {}, route)


def _labels(sent) -> list[str]:
    return [b.get("label") for b in _buttons(sent)] if sent else []


def _text(sent) -> str:
    return "\n".join(str(m.get("text") or m.get("type")) for m in sent)


async def _booked(sessions, pid) -> list[tuple]:
    """これからの予約（日, 開始, 分, 担当）。"""
    async with sessions() as db:
        rows = (
            await db.execute(
                select(Reservation).where(Reservation.patient_id == pid, Reservation.status != "CANCELLED")
            )
        ).scalars().all()
    return sorted(
        (
            r.start_time.astimezone(JST).date().isoformat(),
            r.start_time.astimezone(JST).strftime("%H:%M"),
            int((r.end_time - r.start_time).total_seconds() // 60),
            r.practitioner_id,
        )
        for r in rows
    )


async def _forget_talk(sessions, uid) -> None:
    async with sessions() as db:
        await db.execute(delete(LineUserState).where(LineUserState.line_user_id == uid))
        await db.commit()


def _held(ids, count: int) -> list[tuple]:
    return [
        (_day(5).isoformat(), "13:00", 60, ids["tokita"]),
        (_day(12).isoformat(), "11:00", 60, ids["ueda"]),
    ][:count]


def _stamps(count: int) -> list[str]:
    return [f"{_day(5):%Y/%m/%d} 13:00", f"{_day(12):%Y/%m/%d} 11:00"][:count]


def _not_two_choices(sent, *, shown: list[str], count: int) -> list[str]:
    """2択の返事として足りない所（無ければ空）。"""
    body, wrong = _text(sent), []
    if _labels(sent) != ENTRY_CHOICES:
        wrong.append(f"ボタンが {_labels(sent)}")
    if len(sent) != 1:
        wrong.append(f"返信が {len(sent)}通")
    if "はい" in body or "よろしいですか" in body:
        wrong.append("確認を出した")
    wrong += [f"「{word}」が無い" for word in [*shown, *_stamps(count)] if word not in body]
    today = f"{_md(now_jst().date())}("
    if today in body and today not in " ".join(shown):
        wrong.append("言っていない今日の日付を書いた")
    return [f"{w}：{body!r}" for w in wrong]


async def _asked_two_choices(sessions, ids, uid, pid, name, intent="new", count=1, route="legacy") -> tuple[list, list[str]]:
    text, parse, shown = _wish(name)
    sent = await _say(sessions, uid, text, {**parse, "intent": intent}, route)
    wrong = _not_two_choices(sent, shown=shown, count=count)
    if await _booked(sessions, pid) != _held(ids, count):
        wrong.append("予約が動いた")
    return sent, [f"{text}（{intent}・{count}件・{route}）→ {w}" for w in wrong]


async def _until_done(sessions, uid, sent, parse, answers=(), route="legacy") -> str:
    """「はい」・先頭の候補を押し、聞かれたことに答えて、終わりまで進める。通ってきた返事をつないで返す。"""
    answers, seen = list(answers), []
    for _ in range(8):
        seen.append(_text(sent))
        labels = _labels(sent)
        if not labels and (await _saved(sessions, uid))["mode"] in {None, "idle"} and not answers:
            return "\n---\n".join(seen)
        if "はい" in labels:
            sent = await _press(sessions, uid, sent, "はい", route)
        elif labels and labels != ENTRY_CHOICES:
            sent = await _press(sessions, uid, sent, labels[0], route)
        elif answers:
            text, answer = answers.pop(0)
            sent = await _say(sessions, uid, text, answer, route)
        else:
            break
    raise AssertionError("終わりまで進まない: " + "\n---\n".join(seen))


# ─── A. 内容だけの文 → 覚えたまま2択（Q19・Q21） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["new", "change", "unknown"])
async def test_a_bare_wish_is_asked_which_booking_it_is_about(intent):
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        for name in WISHES:
            await _forget_talk(sessions, uid)
            wrong += (await _asked_two_choices(sessions, ids, uid, pid, name, intent))[1]
    assert not wrong, "\n".join(wrong)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_people_with_two_bookings_are_asked_the_same_way(route):
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 2)
        for name in ["日付と時刻", "時刻だけ", "分数", "担当", "時間帯"]:
            for intent in ["new", "change"]:
                await _forget_talk(sessions, uid)
                wrong += (await _asked_two_choices(sessions, ids, uid, pid, name, intent, count=2, route=route))[1]
    assert not wrong, "\n".join(wrong)


@pytest.mark.asyncio
async def test_a_bare_wish_read_as_a_question_or_other_is_asked_too():
    """AI が「質問」「そのほか」と読んでも、文にたずねる形が無い内容だけの文は2択（AI の読みで分けない）。"""
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        for name in ["日付と時刻お願い", "時刻だけ", "分数", "担当", "頼む聞き方"]:
            for intent in ["question", "other"]:
                await _forget_talk(sessions, uid)
                text, parse, shown = _wish(name)
                read = {**parse, "intent": intent, "has_reservation_intent": intent != "other"}
                sent = await _say(sessions, uid, text, read)
                wrong += [f"{text}（{intent}）→ {w}" for w in _not_two_choices(sent, shown=shown, count=1)]
    assert not wrong, "\n".join(wrong)


async def _scene(sessions, ids, uid, scene, route) -> None:
    """会話の外の場面を、本物の受け答えで作る。終わったとき、これからの予約は1件（5日後 13:00）。"""
    far = _day(20)
    if scene == "確定の直後":
        sent = await _say(sessions, uid, f"{_md(far)}の15時から予約したいです", {"date": far.isoformat(), "time": "15:00"}, route)
        await _until_done(sessions, uid, sent, {}, route=route)
        async with sessions() as db:  # 数をそろえる（取れたことは上で終わりまで進んだので分かる）
            rows = (await db.execute(select(Reservation).where(Reservation.status != "CANCELLED"))).scalars().all()
            late = [r for r in rows if r.start_time.astimezone(JST).date() == far]
            assert len(late) == 1
            late[0].status = "CANCELLED"
            await db.commit()
    elif scene == "取消の直後":
        sent = await _say(sessions, uid, f"{_md(_day(12))}の予約をキャンセルしたいです",
                          {"intent": "cancel", "date": _day(12).isoformat()}, route)
        assert f"{_day(12):%Y/%m/%d}" in _text(sent), sent  # 日付を言ったので、一覧を挟まずにその1件の確認が出る（正解 X1）
        await _until_done(sessions, uid, sent, {}, route=route)
    elif scene == "料金の案内のあと":
        sent = await _say(sessions, uid, "料金はいくらですか", {"intent": "question"}, route)
        assert "料金" in _text(sent), sent
    elif scene == "電話の案内のあと":
        for text in ["あれをこう", "それがその"]:
            sent = await _say(sessions, uid, text, {"intent": "question", "has_reservation_intent": False}, route)
        assert "お電話ください" in _text(sent), sent
    elif scene == "やめた直後":
        await _say(sessions, uid, f"{_md(far)}の15時から予約したいです", {"date": far.isoformat(), "time": "15:00"}, route)
        await _say(sessions, uid, "また連絡します", {"intent": "other", "has_reservation_intent": False}, route)
    assert (await _saved(sessions, uid))["mode"] in {None, "idle"}, scene


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("scene", ["確定の直後", "取消の直後", "料金の案内のあと", "電話の案内のあと", "やめた直後"])
async def test_the_same_question_after_a_talk_is_over(scene, route):
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        for name, intent in [("日付と時刻", "new"), ("時刻だけ", "change"), ("分数", "new"), ("担当", "unknown")]:
            uid, pid = await _newcomer(sessions, ids, menus, 2 if scene == "取消の直後" else 1)
            await _scene(sessions, ids, uid, scene, route)
            wrong += [f"{scene}：{w}" for w in (await _asked_two_choices(sessions, ids, uid, pid, name, intent, route=route))[1]]
    assert not wrong, "\n".join(wrong)


# ─── B. 2択を出さない人・出さない文 ───


@pytest.mark.asyncio
async def test_people_without_a_booking_are_never_asked():
    """これからの予約が無い人は今までどおり（正解 Q19 は予約がある人の決め）。"""
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 0)
        for name in ["日付と時刻", "時刻だけ", "時間帯", "分数", "担当", "全部"]:
            await _forget_talk(sessions, uid)
            text, parse, _shown = _wish(name)
            sent = await _say(sessions, uid, text, {**parse, "intent": "new"})
            if NEW in _labels(sent) or CHANGE in _labels(sent):
                wrong.append(f"{text} → {_text(sent)}")
    assert not wrong, "\n".join(wrong)


def _new_booking_words() -> list[tuple[str, dict]]:
    day, iso = _day(9), _day(9).isoformat()
    at = {"date": iso, "time": "15:00"}
    return [
        (f"{_md(day)}の15時で予約したいです", at),
        (f"{_md(day)}の15時で予約お願いします", at),
        (f"{_md(day)}の15時で予約をお願いしたいです", at),
        ("40分の予約をお願いします", {"duration_minutes": 40}),
        ("予約お願いします", {}),
        ("予約取りたいんですが", {}),
        (f"新しく{_md(day)}の15時で", at),
        (f"もう1件、{_md(day)}の15時でお願いします", at),
        (f"次の予約を{_md(day)}の15時でお願いします", at),
        (f"Can I book {_md(day)} at 3pm?", at),
        (f"いつもので{_md(day)}の15時でお願いします", {**at, "menu_hint": "usual"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["new", "change"])
async def test_words_for_a_new_booking_go_straight_to_a_new_booking(intent):
    """「予約したいです」「もう1件」などがあれば、AI が変更と読んでも新しい予約として進む（正解 IN45・A94・原則2）。"""
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        for text, parse in _new_booking_words():
            await _forget_talk(sessions, uid)
            sent = await _say(sessions, uid, text, {**parse, "intent": intent})
            mode = (await _saved(sessions, uid))["mode"]
            if NEW in _labels(sent):
                wrong.append(f"{text}（{intent}）に2択を挟んだ: {_text(sent)}")
            if "change" in str(mode) or "変更" in _text(sent):
                wrong.append(f"{text}（{intent}）を変更にした: {mode} {_text(sent)}")
        assert await _booked(sessions, pid) == _held(ids, 1)
    assert not wrong, "\n".join(wrong)


def _change_words() -> list[tuple[str, dict]]:
    day, iso, booked = _day(9), _day(9).isoformat(), _day(5)
    return [
        (f"{_md(day)}の15時に変更したいです", {"date": iso, "time": "15:00"}),
        (f"{_md(day)}の15時に変えてください", {"date": iso, "time": "15:00"}),
        ("30分遅らせたいです", {}),
        ("もっと早い時間にできますか", {"constraints": ["earlier"]}),
        ("半分でもいいですか？", {}),
        ("施術時間を40分に変えたいです", {"duration_minutes": 40}),
        ("予約の時間を30分にしてほしいです", {"duration_minutes": 30}),
        ("予約を30分に短くしたい", {"duration_minutes": 30}),
        ("明日の予約、短くしてもらえますか", {}),
        ("予約を90分に延ばしたいです", {"duration_minutes": 90}),
        # 「予約」と書いていなくても、延ばす・短くする は今ある長さがあって言えること（A18）
        ("施術時間を90分に延ばしてください", {"duration_minutes": 90}),
        ("30分に短くしてください", {"duration_minutes": 30}),
        ("施術時間をもう少し伸ばせますか", {}),
        ("担当者を上田先生に変えてもらえますか", {"practitioner": "上田"}),
        (f"{_md(booked)}の予約を{_md(day)}の15時にしてください",
         {"current_date": booked.isoformat(), "date": iso, "time": "15:00"}),
        (f"今の予約を{_md(day)}の15時にしてください", {"date": iso, "time": "15:00"}),
        ("13時の予約を15時にしてください", {"current_time": "13:00", "time": "15:00"}),
    ]


@pytest.mark.parametrize(
    "text", ["腰を伸ばしてほしいです", "40分で腰を伸ばしてください", "施術時間を30分にしてほしいです", "短くなっても大丈夫です", "30分で短くても大丈夫です"]
)
def test_words_that_do_not_stretch_a_booking(text):
    """体を伸ばす話・分数だけの希望（A59）・短くてもよいという許し（A97）は、今ある予約を動かす言葉ではない。"""
    assert not line_module._asks_to_move_or_resize(text)


@pytest.mark.asyncio
async def test_words_for_a_change_go_straight_to_the_change():
    """変更の言葉・今ある予約の名指しがあれば、今までどおり変更へ（正解 F1・F9・F10・F12・原則2）。"""
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        for text, parse in _change_words():
            await _forget_talk(sessions, uid)
            sent = await _say(sessions, uid, text, {**parse, "intent": "change"})
            mode = str((await _saved(sessions, uid))["mode"])
            if NEW in _labels(sent) or "autopilot_change" not in mode:
                wrong.append(f"{text} → {mode} {_labels(sent)} {_text(sent)}")
    assert not wrong, "\n".join(wrong)


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["new", "change"])
async def test_not_being_able_to_come_and_another_day_are_about_the_booking(intent):
    """「行けなくなったので◯日に」「別の日で」は、今ある予約があって言えること。2択を挟まず変更で受ける（正解 Q03・IN27・A53・A54・A65）。"""
    day, iso = _day(9), _day(9).isoformat()
    talk = [
        ("急用で行けなくなりました。来週に回せますか", {}, None),
        ("今日行けなくなったので、また別の日でお願いします", {"date": now_jst().date().isoformat()}, None),
        (f"仕事が入って行けないので{_md(day)}の15時でお願いします", {"date": iso, "time": "15:00"}, "15:00"),
        ("別の日でお願いします", {}, None),
        ("別の日の15時で", {"date": now_jst().date().isoformat(), "time": "15:00"}, None),
        ("違う日にできますか", {}, None),
    ]
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        for text, parse, clock in talk:
            await _forget_talk(sessions, uid)
            sent = await _say(sessions, uid, text, {**parse, "intent": intent})
            mode = str((await _saved(sessions, uid))["mode"])
            if NEW in _labels(sent) or "autopilot_change" not in mode or (clock and clock not in _text(sent)):
                wrong.append(f"{text}（{intent}）→ {mode} {_labels(sent)} {_text(sent)}")
            if clock is None and ("はい" in _labels(sent) or _md(now_jst().date()) + "(" in _text(sent)):
                wrong.append(f"{text}（{intent}）で、言っていない日への確認・行けない日の空きを出した: {_text(sent)}")
        assert await _booked(sessions, pid) == _held(ids, 1)
    assert not wrong, "\n".join(wrong)


def _openings_questions() -> list[tuple[str, dict]]:
    day, iso, today = _day(9), _day(9).isoformat(), now_jst().date().isoformat()
    return [
        (f"{_md(day)}の15時は空いてますか？", {"date": iso, "time": "15:00"}),
        (f"{_md(day)}の午後は空いてますか？", {"date": iso}),
        ("今日いけますか？", {"date": today}),
        (f"{_md(day)}の15時に予約できますか？", {"date": iso, "time": "15:00"}),
        (f"{_md(day)}の15時でもいいですか？", {"date": iso, "time": "15:00"}),
        ("時田先生の空いているお時間は？", {"practitioner": "時田"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["new", "change", "question"])
async def test_asking_for_openings_is_answered_without_the_question(intent):
    """空き・予約できるかをたずねる文は、2択を挟まず、今ある予約にも触れない（正解 A35・D9・原則2）。"""
    wrong: list[str] = []
    answered: list[str] = []

    async def compose(situation, context, _parsed=None):
        answered.append(f"{situation}:{(context or {}).get('category')}")
        return "お答えします。"

    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        for text, parse in _openings_questions():
            await _forget_talk(sessions, uid)
            with patch("app.api.line._compose_autopilot_reply", new=compose):
                sent = await _say(sessions, uid, text, {**parse, "intent": intent})
            mode = str((await _saved(sessions, uid) or {}).get("mode"))
            if NEW in _labels(sent) or "autopilot_change" in mode or "変更" in _text(sent):
                wrong.append(f"{text}（{intent}）→ {mode} {_labels(sent)} {_text(sent)}")
        assert await _booked(sessions, pid) == _held(ids, 1)
    assert not wrong, "\n".join(wrong)
    if intent == "change":
        assert "answer_question:availability" in answered, answered


@pytest.mark.asyncio
async def test_other_talk_is_not_turned_into_the_question():
    """遅刻・到着の連絡、料金、予約の確認、あいさつ、雑談に2択を出さない（正解 I4・Q31・B6・A43・A83・A89）。"""
    today, tomorrow = now_jst().date(), _day(1)
    chat = {"intent": "other", "has_reservation_intent": False, "reply_action": "no_reply"}
    talk = [
        ("15時に着きます", {"intent": "change", "time": "15:00", "date": today.isoformat()}),
        ("10分ほど遅れそうです", {"intent": "change", "duration_minutes": 10}),
        ("料金はいくらですか", {"intent": "question"}),
        ("次の予約いつでしたっけ", {"intent": "question"}),
        ("ありがとうございます", chat),
        ("明日は雨ですね", {**chat, "date": tomorrow.isoformat()}),
        ("明日よろしくお願いします", {**chat, "date": tomorrow.isoformat()}),
        ("明日は雨ですね", {**chat, "intent": "question", "date": tomorrow.isoformat()}),
        ("明日遅刻しそうです", {"intent": "change", "date": tomorrow.isoformat()}),
        ("今日は無理です", {"intent": "change", "date": today.isoformat()}),
        ("体調が悪くて今日は無理かもしれません", {"intent": "new", "date": today.isoformat()}),
        ("来週の予約、何時からだっけ", {"intent": "question"}),
        (f"{_md(_day(5))}の予約は13時でしたっけ", {"intent": "question", "date": _day(5).isoformat(), "time": "13:00"}),
        (f"{_md(_day(5))}の予約をキャンセルしたいです", {"intent": "cancel", "date": _day(5).isoformat()}),
        ("母の予約をお願いしたいです", {"intent": "new"}),
    ]
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        for text, parse in talk:
            await _forget_talk(sessions, uid)
            sent = await _say(sessions, uid, text, parse)
            if NEW in _labels(sent):
                wrong.append(f"{text} → {_text(sent)}")
            # あいさつ・雑談への今の返事は、この確かめの受け持ちではない（2択を出さないことだけを見る）
            if "はい" in _labels(sent) and parse.get("reply_action") != "no_reply" and "予約を" not in text:
                wrong.append(f"{text} に確認を出した: {_text(sent)}")
            if "今日は" in text and "無理" in text and _md(today) + "(" in _text(sent):
                wrong.append(f"{text} に、断った今日の空きを出した: {_text(sent)}")
            if "遅刻" in text and "施術時間が短くなる" not in _text(sent):
                wrong.append(f"{text} を遅刻の連絡として受けていない: {_text(sent)}")
        assert await _booked(sessions, pid) == _held(ids, 1)
    assert not wrong, "\n".join(wrong)


@pytest.mark.asyncio
async def test_the_question_is_not_asked_in_the_middle_of_a_procedure():
    """新しい予約の途中の言い直し（Q41）・変更の途中（Q21）・入口のボタンのあと（F11・C9）では聞かない。"""
    day, later = _day(9), _day(10)
    at = {"date": day.isoformat(), "time": "15:00"}
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _say(sessions, uid, f"{_md(day)}の15時から予約したいです", at)
        sent = await _say(sessions, uid, f"{_md(later)}の16時で", {"date": later.isoformat(), "time": "16:00"})
        assert NEW not in _labels(sent), sent
        assert "今のご予約" not in _text(sent)

        await _forget_talk(sessions, uid)
        await _say(sessions, uid, "予約を変更したいです", {"intent": "change"})
        sent = await _say(sessions, uid, f"{_md(day)}の15時で", {**at, "intent": "new"})
        assert _labels(sent) == ["はい", "いいえ"] and "変更" in _text(sent), sent

        for opened in ["予約", "予約/変更"]:
            await _forget_talk(sessions, uid)
            sent = await _say(sessions, uid, opened, {})
            if opened == "予約/変更":
                assert _labels(sent) == ENTRY_CHOICES
                await _press(sessions, uid, sent, NEW)
            for name in ["日付と時刻", "分数"]:
                text, parse, _shown = _wish(name)
                sent = await _say(sessions, uid, text, parse)
                assert NEW not in _labels(sent), f"{opened} のあとの {text}: {_text(sent)}"
        assert await _booked(sessions, pid) == _held(ids, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["new", "change", "unknown"])
async def test_after_a_finished_change_the_same_booking_is_changed(intent):
    """変更を終えた直後は、直前の予約の、言われた部分だけを動かす確認（正解 Q21・Q31）。2択を出さない。"""
    async with _opened() as (sessions, ids, menus):
        for text, parse, after in [
            ("16時で", {"time": "16:00"}, (_day(6).isoformat(), "16:00", 60, ids["tokita"])),
            ("上田先生で", {"practitioner": "上田"}, (_day(6).isoformat(), "15:00", 60, ids["ueda"])),
            ("40分で", {"duration_minutes": 40}, (_day(6).isoformat(), "15:00", 40, ids["tokita"])),
        ]:
            uid, pid = await _newcomer(sessions, ids, menus, 1)
            sent = await _say(sessions, uid, f"{_md(_day(6))}の15時に変更したいです",
                              {"intent": "change", "date": _day(6).isoformat(), "time": "15:00"})
            await _until_done(sessions, uid, sent, {})
            sent = await _say(sessions, uid, text, {**parse, "intent": intent})
            assert _labels(sent) == ["はい", "いいえ"] and "変更" in _text(sent), f"{text}（{intent}）→ {_text(sent)}"
            await _until_done(sessions, uid, sent, {})
            assert await _booked(sessions, pid) == [after], text
        # 新しい予約の言葉があれば新しい予約（正解 IN45）
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        sent = await _say(sessions, uid, f"{_md(_day(6))}の15時に変更したいです",
                          {"intent": "change", "date": _day(6).isoformat(), "time": "15:00"})
        await _until_done(sessions, uid, sent, {})
        sent = await _say(sessions, uid, f"{_md(_day(9))}の15時で予約したいです",
                          {"intent": intent, "date": _day(9).isoformat(), "time": "15:00"})
        await _until_done(sessions, uid, sent, {})
        assert await _booked(sessions, pid) == [
            (_day(6).isoformat(), "15:00", 60, ids["tokita"]), (_day(9).isoformat(), "15:00", 60, ids["tokita"])
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 2])
async def test_right_after_the_late_notice_the_booking_is_changed(count):
    """遅刻の案内（「お時間の変更はこのチャットで承れます」）の直後は変更の話（正解 Q31・IN45）。2択を出さない。"""
    async with _opened() as (sessions, ids, menus):
        for text, parse in [("16時で", {"time": "16:00"}), ("40分で", {"duration_minutes": 40}), ("上田先生で", {"practitioner": "上田"})]:
            uid, pid = await _newcomer(sessions, ids, menus, count)
            await _say(sessions, uid, "10分ほど遅れそうです", {"intent": "change", "duration_minutes": 10})
            sent = await _say(sessions, uid, text, {**parse, "intent": "new"})
            assert NEW not in _labels(sent), f"{text}: {_text(sent)}"
            assert "autopilot_change" in str((await _saved(sessions, uid))["mode"]), f"{text}: {_text(sent)}"
            assert await _booked(sessions, pid) == _held(ids, count)


@pytest.mark.asyncio
async def test_a_time_right_after_an_answer_about_openings_is_a_new_booking_on_that_day():
    """空きを答えた直後の「15時で」は、答えた日の話として確認へ進む（正解 Q19 の3つ目）。2択を出さない。"""
    day = _day(9)
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _say(sessions, uid, f"{_md(day)}の午後は空いてますか？", {"intent": "question", "date": day.isoformat()})
        sent = await _say(sessions, uid, "15時で", {"intent": "new", "time": "15:00"})
        assert NEW not in _labels(sent), sent
        await _until_done(sessions, uid, sent, {})
        assert await _booked(sessions, pid) == [*_held(ids, 1), (day.isoformat(), "15:00", 60, ids["tokita"])]
        # 効くのは、答えのすぐ次の1通だけ
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _say(sessions, uid, f"{_md(day)}の午後は空いてますか？", {"intent": "question", "date": day.isoformat()})
        await _say(sessions, uid, "料金はいくらですか", {"intent": "question"})
        sent = await _say(sessions, uid, "15時で", {"intent": "new", "time": "15:00"})
        assert _labels(sent) == ENTRY_CHOICES, sent


# ─── C. 答えのあと、覚えた内容で進む ───


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["new", "change"])
@pytest.mark.parametrize("choice", [NEW, CHANGE])
async def test_every_wish_goes_the_way_that_was_chosen(choice, intent):
    """どの言い方で2択になっても、進む向きを決めるのは押されたボタンだけ。言った文の言葉では決め直さない（正解 Q21・H3）。"""
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        for name in WISHES:
            await _forget_talk(sessions, uid)
            text, parse, _ = _wish(name)
            sent = await _say(sessions, uid, text, {**parse, "intent": intent})
            sent = await _press(sessions, uid, sent, choice)
            mode, body = str((await _saved(sessions, uid))["mode"]), _text(sent)
            if name == "2人":  # 1名分の予約であることと、お電話の案内は、選んだあとの返事に必ず付く（CD98）
                assert ONE_PERSON_NOTE in body, body
                body = body.replace(ONE_PERSON_NOTE, "")
            changing = mode.startswith("autopilot_change") or "現在のご予約" in body or "変更" in body
            if changing != (choice == CHANGE) or "お電話" in body or "理解でき" in body:
                wrong.append(f"{text} →［{choice}］→ {mode} {_labels(sent)} {body!r}")
        assert await _booked(sessions, pid) == _held(ids, 1)
    assert not wrong, "\n".join(wrong)


@pytest.mark.asyncio
async def test_days_refused_are_not_repeated_as_the_wish():
    """「土日は無理です」を「土日 ですね。」と返さない（正解 B2：事実のとおりに書く）。"""
    async with _opened() as (sessions, ids, menus):
        uid, _ = await _newcomer(sessions, ids, menus, 1)
        for text, shown in (("土日は無理です", False), ("土日は難しいので平日で", None), ("土日でお願いします", True)):
            await _forget_talk(sessions, uid)
            sent = await _say(sessions, uid, text, {"intent": "new"})
            assert _labels(sent) == ENTRY_CHOICES, (text, sent)
            if shown is not None:
                assert ("土日 ですね" in _text(sent)) is shown, sent
            assert "平日" not in text or "土日 ですね" not in _text(sent), sent


def _answers_for_new(name: str) -> list[tuple[str, dict]]:
    """［新しく予約する］のあと、足りない日付・時刻を聞かれたときの答え。"""
    day = _day(9)
    if name == "時刻だけ":
        return [(f"{_md(day)}で", {"date": day.isoformat()})]
    if name in {"分数", "担当"}:
        return [(f"{_md(day)}の15時で", {"date": day.isoformat(), "time": "15:00"})]
    return []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("name", ["日付と時刻お願い", "時刻だけ", "時間帯", "分数", "担当", "全部"])
async def test_new_goes_on_with_what_was_said(name, route):
    """［新しく予約する］→ 覚えた内容のまま新しい予約が取れ、今ある予約は動かない（正解 F11・Q19・C2）。"""
    day = _day(9).isoformat()
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        sent, wrong = await _asked_two_choices(sessions, ids, uid, pid, name, "change", route=route)
        assert not wrong, wrong
        sent = await _press(sessions, uid, sent, NEW, route)
        assert NEW not in _labels(sent), sent
        if name == "時刻だけ":
            assert _md(now_jst().date()) + "(" not in _text(sent)  # 今日と決めつけない（Q19）
        seen = await _until_done(sessions, uid, sent, {}, _answers_for_new(name), route)
        booked = await _booked(sessions, pid)
        assert booked[0] == _held(ids, 1)[0], seen
        assert len(booked) == 2, seen
        want = {
            "日付と時刻お願い": (day, "15:00", 60, ids["tokita"]),
            "時刻だけ": (day, "14:30", 60, ids["tokita"]),
            "分数": (day, "15:00", 40, ids["tokita"]),
            "担当": (day, "15:00", 60, ids["ueda"]),
            "全部": (day, "15:00", 40, ids["ueda"]),
        }.get(name)
        if want:
            assert booked[1] == want, seen
        else:  # 時間帯：その日の午後の枠
            assert booked[1][0] == day and booked[1][1] >= "12:00", seen


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize("name", ["日付だけ", "日付と時刻お願い", "時刻だけ", "時間帯", "分数", "担当", "全部"])
async def test_change_goes_on_with_what_was_said(name, count):
    """［予約を変更する］→ 1件なら言われた部分だけを動かす確認（元の日時つき）、2件なら一覧で選んでから（正解 X1・E4・F6・Q14）。"""
    day = _day(9).isoformat()
    route = ROUTES[count - 1]
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, count)
        sent, wrong = await _asked_two_choices(sessions, ids, uid, pid, name, "new", count=count, route=route)
        assert not wrong, wrong
        sent = await _press(sessions, uid, sent, CHANGE, route)
        assert NEW not in _labels(sent), sent
        if count == 2:
            assert (await _saved(sessions, uid))["mode"] == "autopilot_change_select", sent
            sent = await _press(sessions, uid, sent, f"{_day(5):%m/%d}", route)
        if name in {"日付と時刻お願い", "時刻だけ", "分数", "担当", "全部"}:
            assert _labels(sent) == ["はい", "いいえ"], sent
            assert f"{_day(5).month}/{_day(5).day}" in _text(sent) or f"{_day(5):%Y/%m/%d}" in _text(sent), "元の日時が無い"
        seen = await _until_done(sessions, uid, sent, {}, route=route)
        booked = await _booked(sessions, pid)
        assert len(booked) == count, seen
        moved = [row for row in booked if row != _held(ids, 2)[1]]
        want = {
            "日付と時刻お願い": (day, "15:00", 60, ids["tokita"]),
            "時刻だけ": (_day(5).isoformat(), "14:30", 60, ids["tokita"]),
            "分数": (_day(5).isoformat(), "13:00", 40, ids["tokita"]),
            "担当": (_day(5).isoformat(), "13:00", 60, ids["ueda"]),
            "全部": (day, "15:00", 40, ids["ueda"]),
        }.get(name)
        if want:
            assert moved == [want], seen
        else:
            assert len(moved) == 1 and moved[0][0] == day, seen
            assert name == "日付だけ" or moved[0][1] >= "12:00", seen


# ─── D. 2択への、ボタンでない答え ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice", "replies"),
    [
        ("new", ["新しく", "新規で", "新しく予約する", "上で", "1番", "①", "新しい方で", "予約したいです", "新規でお願いします"]),
        ("change", ["変更で", "変更の方で", "予約を変更する", "下で", "2番", "変更したいです", "変更でお願いします", "2"]),
    ],
)
async def test_answers_in_words_are_taken(choice, replies):
    day = _day(9).isoformat()
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        for reply in replies:
            uid, pid = await _newcomer(sessions, ids, menus, 1)
            await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻")
            sent = await _say(sessions, uid, reply, {"intent": "change" if choice == "change" else "new"})
            if NEW in _labels(sent) or not _labels(sent):
                wrong.append(f"{reply} → {_labels(sent)} {_text(sent)}")
                continue
            seen = await _until_done(sessions, uid, sent, {})
            asked = (day, "15:00", 60, ids["tokita"])
            want = [*_held(ids, 1), asked] if choice == "new" else [asked]
            if await _booked(sessions, pid) != want:
                wrong.append(f"{reply} → {await _booked(sessions, pid)} {seen}")
    assert not wrong, "\n".join(wrong)


@pytest.mark.asyncio
async def test_other_talk_in_front_of_the_choices():
    """2択の前で言われた、内容の言い足しではない話（正誤表 P08）。その日を、覚えた希望の日に混ぜない。"""
    day, today, tomorrow = _day(9), now_jst().date(), _day(1)
    held = f"{_day(5).month}/{_day(5).day}"
    chat = {"intent": "other", "has_reservation_intent": False, "reply_action": "no_reply"}
    talk = [
        # 言った文・読み取り・そのあとの場面・返事に入る語（None は返信しない）
        ("別の日にしたいです", {"intent": "new"}, "autopilot_change", held),  # A65
        ("違う日にできますか", {"intent": "question"}, "autopilot_change", held),
        ("行けなくなりました", {"intent": "cancel"}, "autopilot_cancel_confirm", "キャンセルしてよろしいですか"),  # A38
        ("行けなくなりました", {"intent": "change"}, "autopilot_cancel_confirm", "キャンセルしてよろしいですか"),
        ("行けなくなりました", {"intent": "new"}, "autopilot_cancel_confirm", "キャンセルしてよろしいですか"),
        # 移したい日を言っているのに AI が日付を返さなかったとき。取消の確認にはしない
        (f"行けなくなったので{_md(_day(11))}にしてください", {"intent": "change"}, "autopilot_change", held),
        (
            f"行けなくなったので{_md(_day(11))}の16時で",
            {"intent": "new", "date": _day(11).isoformat(), "time": "16:00"},
            "autopilot_change",
            f"{_md(_day(11))}(",
        ),  # A54
        ("今日は無理です", {"intent": "new", "date": today.isoformat()}, "autopilot_change", held),  # A92
        ("明日遅刻しそうです", {"intent": "change", "date": tomorrow.isoformat()}, "autopilot_entry_choice", "施術時間が短くなる"),
        ("明日は雨ですね", {**chat, "date": tomorrow.isoformat()}, "autopilot_entry_choice", None),
        ("いつもので", {"intent": "new"}, "autopilot_confirm_usual", "いつもの"),  # A26
    ]
    wrong: list[str] = []
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        for text, parse, mode, shown in talk:
            await _forget_talk(sessions, uid)
            await _say(sessions, uid, f"{_md(day)}の15時で", {"intent": "new", "date": day.isoformat(), "time": "15:00"})
            sent = await _say(sessions, uid, text, parse)
            now_mode = str((await _saved(sessions, uid))["mode"])
            if mode not in now_mode or (shown not in _text(sent) if shown else bool(sent)):
                wrong.append(f"{text}（{parse['intent']}）→ {now_mode} {_labels(sent)} {_text(sent) if sent else '返信なし'}")
            if sent and any(f"{_md(other)}(" in _text(sent) for other in [today, tomorrow]):
                wrong.append(f"{text} の日を、希望の日に混ぜた: {_text(sent)}")
        assert await _booked(sessions, pid) == _held(ids, 1)
    assert not wrong, "\n".join(wrong)


@pytest.mark.asyncio
async def test_words_added_to_the_wish_go_on_as_a_new_booking():
    """別の日時は差し替え、足りなかった中身は足して、2択を出し直さずに新しい予約として進む（正解 Q13・A94・A87）。

    以前は「2択を出し直す」と書いていたが、オーナーの判断 Q13（ボタンの前に日時・担当を言われたら新規として進める）に合わせて直した。
    """
    day, other = _day(9), _day(10)
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻お願い")
        sent = await _say(sessions, uid, "やっぱり16時で", {"intent": "new", "time": "16:00"})
        assert not {NEW, CHANGE} & set(_labels(sent)), sent
        # そのあとの言い直しは、新しい予約の途中の言い直し（Q41）
        sent = await _say(sessions, uid, f"{_md(other)}で", {"intent": "change", "date": other.isoformat()})
        assert not {NEW, CHANGE} & set(_labels(sent)), sent
        assert await _booked(sessions, pid) == _held(ids, 1)
        await _until_done(sessions, uid, sent, {})
        assert await _booked(sessions, pid) == [*_held(ids, 1), (other.isoformat(), "16:00", 60, ids["tokita"])]

        # 内容と一緒に、どちらかを答えた
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻お願い")
        sent = await _say(sessions, uid, "新しく、17時で", {"intent": "new", "time": "17:00"})
        await _until_done(sessions, uid, sent, {})
        assert await _booked(sessions, pid) == [*_held(ids, 1), (day.isoformat(), "17:00", 60, ids["tokita"])]


@pytest.mark.asyncio
async def test_cancelling_from_the_question_goes_to_the_cancel():
    """「キャンセルしたい」は取消の道へ（正解 G1）。覚えた内容は残さない。"""
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻")
        sent = await _say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        saved = await _saved(sessions, uid)
        assert "autopilot_cancel" in saved["mode"], sent
        assert _day(9).isoformat() not in str(saved["draft"])
        await _until_done(sessions, uid, sent, {})
        assert await _booked(sessions, pid) == []


@pytest.mark.asyncio
async def test_unreadable_replies_are_asked_again_then_guided():
    """意味の分からない返事は2択を出し直し、続いたらやり直しの案内（正解 I1・Q30）。「はい」だけでも決めつけない。"""
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻")
        sent = await _say(sessions, uid, "はい", {"intent": "other", "polarity": "affirmative", "has_reservation_intent": False})
        assert _labels(sent) == ENTRY_CHOICES and "15:00" in _text(sent), sent
        sent = await _say(sessions, uid, "あれをこう", {"intent": "other", "has_reservation_intent": False})
        assert "最初からやり直してください" in _text(sent), sent
        saved = await _saved(sessions, uid)
        assert saved["mode"] == "idle" and _day(9).isoformat() not in str(saved["draft"])
        assert await _booked(sessions, pid) == _held(ids, 1)


@pytest.mark.asyncio
async def test_a_question_in_between_is_answered_and_the_choices_stay():
    """途中の料金・空きの質問には答えて、2択を出し直す（正解 Q27・D9）。お礼には返信しない（Q29）。"""
    async def compose(_situation, _context, _parsed=None):
        return "空きをお答えします。"

    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻")
        sent = await _say(sessions, uid, "料金はいくらですか", {"intent": "question"})
        assert _labels(sent) == ENTRY_CHOICES and "料金" in _text(sent) and "15:00" in _text(sent), sent
        with patch("app.api.line._compose_autopilot_reply", new=compose):
            sent = await _say(sessions, uid, f"{_md(_day(10))}の午後は空いてますか？",
                              {"intent": "question", "date": _day(10).isoformat()})
        assert _labels(sent) == ENTRY_CHOICES and "空きをお答えします" in _text(sent) and "15:00" in _text(sent), sent
        before = await _saved(sessions, uid)
        assert await _say(sessions, uid, "ありがとうございます", {"intent": "other", "has_reservation_intent": False}) == []
        assert (await _saved(sessions, uid))["mode"] == before["mode"]
        sent = await _press(sessions, uid, sent, CHANGE)
        await _until_done(sessions, uid, sent, {})
        assert await _booked(sessions, pid) == [(_day(9).isoformat(), "15:00", 60, ids["tokita"])]


@pytest.mark.asyncio
async def test_pictures_and_stickers_keep_the_question():
    """画像には文字で送ってほしい旨＋2択、スタンプには返信しない。覚えた内容は消えない（正解 CD74・Q28・Q29）。"""
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        asked, _ = await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻")
        before = await _saved(sessions, uid)
        sent = await _flow(sessions, [_event(uid, "image")], {}, "legacy")
        assert "文字でお送りください" in _text(sent) and _labels(sent) == ENTRY_CHOICES, sent
        assert await _flow(sessions, [_event(uid, "sticker", packageId="1", stickerId="1")], {}, "legacy") == []
        after = await _saved(sessions, uid)
        assert (after["mode"], after["draft"]) == (before["mode"], before["draft"])
        sent = await _press(sessions, uid, asked, NEW)
        await _until_done(sessions, uid, sent, {})
        assert (_day(9).isoformat(), "15:00", 60, ids["tokita"]) in await _booked(sessions, pid)


@pytest.mark.asyncio
async def test_giving_up_ends_quietly():
    """「やっぱりやめます」は、予約に触れずに終える（正解 Q06・Q08）。"""
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻")
        await _say(sessions, uid, "やっぱりやめます", {"intent": "cancel"})
        saved = await _saved(sessions, uid)
        assert saved["mode"] == "idle" and _day(9).isoformat() not in str(saved["draft"])
        assert await _booked(sessions, pid) == _held(ids, 1)


# ─── E. 古いボタン・日またぎ ───


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ENTRY_CHOICES)
async def test_an_old_button_does_not_bring_the_wish_into_another_talk(label):
    """別の話が始まったあとに古い2択を押しても、覚えていた内容を混ぜない。日をまたいだ内容も使わない（正解 Q43・X9）。"""
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        asked, _ = await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻")
        await _say(sessions, uid, f"{_md(_day(11))}の17時から予約したいです",
                   {"intent": "new", "date": _day(11).isoformat(), "time": "17:00"})
        sent = await _press(sessions, uid, asked, label)
        for day in (_day(9), _day(11)):
            assert _md(day) + "(" not in _text(sent), sent
        assert "15:00" not in _text(sent) and "17:00" not in _text(sent), sent

        uid, pid = await _newcomer(sessions, ids, menus, 1)
        asked, _ = await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻")
        await _age_conversation(sessions, uid, days=1)
        sent = await _press(sessions, uid, asked, label)
        assert sent and "15:00" not in _text(sent), sent
        assert _day(9).isoformat() not in str((await _saved(sessions, uid))["draft"])
        assert await _booked(sessions, pid) == _held(ids, 1)


@pytest.mark.asyncio
async def test_a_wish_from_yesterday_is_dropped():
    """2択のまま日をまたいだ文字の答えは、前の日の内容で進めない（正解 Q43）。"""
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        await _asked_two_choices(sessions, ids, uid, pid, "日付と時刻")
        await _age_conversation(sessions, uid, days=1)
        sent = await _say(sessions, uid, "変更で", {"intent": "change"})
        assert "15:00" not in _text(sent), sent
        assert await _booked(sessions, pid) == _held(ids, 1)


# ─── F. 料金と一緒・「1日」 ───


@pytest.mark.asyncio
async def test_a_wish_with_the_price_gets_both_in_one_reply():
    """「15時でお願いします。あと、料金もいくらですか？」→ 料金の決まった文と2択を1通で（正解 A63・B6・Q14）。"""
    day = _day(9)
    async with _opened() as (sessions, ids, menus):
        for intent in ["new", "question", "change"]:
            uid, pid = await _newcomer(sessions, ids, menus, 1)
            sent = await _say(sessions, uid, f"{_md(day)}の15時でお願いします。あと、料金もいくらですか？",
                              {"intent": intent, "date": day.isoformat(), "time": "15:00"})
            assert _labels(sent) == ENTRY_CHOICES, sent
            assert "料金" in _text(sent) and "15:00" in _text(sent), sent
            sent = await _press(sessions, uid, sent, CHANGE)
            assert "15:00" in _text(sent) and _labels(sent) == ["はい", "いいえ"], sent
            await _until_done(sessions, uid, sent, {})
            assert await _booked(sessions, pid) == [(day.isoformat(), "15:00", 60, ids["tokita"])]


@pytest.mark.asyncio
async def test_first_day_is_confirmed_before_the_question():
    """「1日の午後で」は、先に「◯/1のことでしょうか？」、そのあと2択（正解 E2・A68・Q19）。"""
    today = now_jst().date()
    first = (today.replace(day=1) + timedelta(days=32)).replace(day=1) if today.day > 1 else today
    async with _opened() as (sessions, ids, menus):
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        sent = await _say(sessions, uid, "1日の午後で", {"intent": "new", "date": first.isoformat()})
        assert _labels(sent) == ["はい", "いいえ"] and _md(first) in _text(sent), sent
        sent = await _press(sessions, uid, sent, "はい")
        assert not _not_two_choices(sent, shown=[_md(first), "午後"], count=1), sent
        sent = await _press(sessions, uid, sent, CHANGE)
        assert NEW not in _labels(sent) and _md(first) in _text(sent), sent
        # 予約したいと言っていれば、2択を挟まない
        uid, pid = await _newcomer(sessions, ids, menus, 1)
        sent = await _say(sessions, uid, "1日の午後で予約したいです", {"intent": "new", "date": first.isoformat()})
        sent = await _press(sessions, uid, sent, "はい")
        assert NEW not in _labels(sent), sent
