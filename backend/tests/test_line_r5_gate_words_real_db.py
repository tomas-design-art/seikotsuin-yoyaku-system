"""ずらす文（F9）・もっと早く／遅く（F12・A27）・施術時間（F6・F10）・また連絡します（A42）を取り違えない
（会話をやめる読み取りより先に受ける直し＝CD51・D19・I4・F9 の点検で見つけた穴）。

正解は docs/line-autopilot/01_正解の一覧.md（I4・F6・F7・F9・F10・F12・D19）と
03_場面と言い方の正誤表.md（A20・A27・A42・A59・A98・A99・CD49〜CD53）。

Claude Code が決めたこと：
- ずらす語は動詞の形（遅らせる・早める・繰り上げる）だけにする。「早めで」「早めがいい」「もう少し早めたい」は
  F12（今の予約の日の、今より早い枠を候補にする）で受け、何分ずらすかは聞かない。
- 「遅らせなくて大丈夫です」（否定）・「遅らせてしまいすみません」（おわび）は、ずらす希望ではない。
- 「何分ほどずらしますか？」への返事は、量が1つに決まるときだけ使う。2つあれば聞き直す。聞いた向きは次の1通だけ使う。
- 「明日また連絡します」の明日は、予約の希望日ではない（A42）。
- 変更先の今日が取れなかったあとの「今日は無理です」は、取消と読まず、変更の話のまま何日かを聞く（A99・CD51・CD53）。
- 「もっと遅い時間」の候補は、今の開始から施術時間ぶんあけた時刻から並べる（X9 の並べ方）。
- 向きの無い「30分ずらしたい」は、前か後ろかを決めつけず、施術時間にも読まない（F9）。日時（どう変えるか）を聞く。
- 遅刻の案内のあとの「30分早く着きそうです」は着く時刻の知らせ。開始をずらす頼みではないので、了解で終える（I4）。
- 「今日は無理なので、明日の14時で」の14時は、明日に頼んだ時刻（CD50）。理由の中の時刻（CD63）とは区切りで分ける。

「いま」を固定するテストは 2026-12-22(火) 10:15。AI の読み取りは固定の値（Gemini は呼ばない）。
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app.api import line
from app.utils.datetime_jst import JST
from tests import test_line_change_shorten_real_db as shorten
from tests.test_line_change_buttons_real_db import _get, _reserve
from tests.test_line_change_cancel_real_db import _at, _day, clinic, send
from tests.test_line_change_cancel_real_db import _state as _live_state
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_e2e_findings_real_db import _usual_patient
from tests.test_line_menu_real_db import _reservations
from tests.test_line_r5_gate_real_db import _ABANDON, _RESTART, _late_then
from tests.test_line_same_day_lead_real_db import _now, _say_at, _state
from tests.test_line_shorten_real_db import TODAY, TOMORROW, _block, _booked
from tests.test_line_today_options_real_db import (
    _APOLOGY,
    _ask,
    _declined_today,
    _other_day,
    _ready,
    _usual,
)

_OTHER = {"intent": "other", "has_reservation_intent": False, "reply_action": "no_reply"}
_CONTINUE = {"action": "continue", "confidence": "high"}
_CHANGE_APOLOGY = "本日はご変更をお取りできず申し訳ございません"


def _change(**extra) -> dict:
    return {"intent": "change", "has_reservation_intent": True, "constraints": [], **extra}


def _control(result: dict):
    return patch("app.api.line.classify_conversation_control", new=AsyncMock(return_value=result))


def _candidates(state: dict) -> list[dict]:
    return ((state.get("draft") or {}).get("autopilot_offer") or {}).get("candidates") or []


# ─── F9：ずらす量 ───


@pytest.mark.parametrize(
    "text, minutes",
    [
        ("やっぱり遅らせたいです。30分くらい", 30),
        ("遅らせてもいいですか？30分くらい", 30),
        ("遅らせたい\n30分", 30),
        ("1時間30分遅らせたい", 90),
        ("遅らせたいんですけど、1時間30分", 90),
        ("予約を30分早めに変更したい", -30),
        ("30分遅らせていただけないでしょうか", 30),
        ("30分遅らせないと間に合いません", 30),
        ("30分遅らせてしまっても大丈夫ですか", 30),
        ("30分後ろにずらしてください", 30),
        ("後ろに30分ずらしてください", 30),
        ("30分後にずらしたいです", 30),
        ("1時間ほど後ろへずらせますか", 60),
        ("前に30分ずらしてほしいです", -30),
        ("30分前にずらしたいです", -30),
        ("後ろに30分ずらしていただいた方が助かります", 30),
    ],
)
def test_the_shift_amount_is_read_across_sentences_and_with_polite_requests(text, minutes):
    assert line._shift_request_minutes(text) == minutes


@pytest.mark.parametrize(
    "text",
    [
        "30分遅らせなくて大丈夫です",
        "30分遅らせないでください",
        "30分遅らせたくないです",
        "30分後ろにずらさなくて大丈夫です",
        "後ろに30分ずらさなくて大丈夫です",
        "30分後ろにずらす必要はないです",
        "30分ずらしたいです",
        "14時の30分前にずらしてください",
        "前に30分ずらしてもらった予約のことです",
        "30分遅らせてしまい申し訳ございません",
        "早めがいいです、30分で",
        "遅らせたいのですが、施術は30分で",
        "早めて60分コースで",
        "遅らせたいです、あと5分で着きます",
        "遅らせたいです。15時か16時",
    ],
)
def test_negation_apology_and_treatment_minutes_are_not_a_shift_amount(text):
    assert line._shift_request_minutes(text) is None


@pytest.mark.parametrize(
    "text, direction",
    [
        ("遅らせたいです", "later"),
        ("遅らせてもらえないでしょうか", "later"),
        ("遅らせられますか", "later"),
        ("遅くしたいです", "later"),
        ("繰り下げてほしいです", "later"),
        ("早めたいです", "earlier"),
        ("早めてもらえますか", "earlier"),
        ("早められますか", "earlier"),
        ("繰り上げたいです", "earlier"),
        ("前倒ししたいです", "earlier"),
    ],
)
def test_a_shift_verb_without_an_amount_has_a_direction(text, direction):
    assert line._shift_word_without_amount(text) == direction


@pytest.mark.parametrize(
    "text",
    [
        "夜遅くしか行けないです",
        "早めがいいです",
        "早めでお願いします",
        "もう少し早めでお願いします",
        "なるべく早めで",
        "もっと早くしたいです",
        "もっと遅くしたいです",
        "もう少し早めたいです",
        "もう少し遅らせたいです",
        "遅らせなくて大丈夫です",
        "遅らせずに行きます",
        "早めなくていいです",
        "前倒ししなくて大丈夫です",
        "遅らせてしまいすみません",
        "お待たせして遅らせてしまい申し訳ないです",
    ],
)
def test_adjectives_comparisons_negation_and_apology_do_not_ask_how_many_minutes(text):
    assert line._shift_word_without_amount(text) is None


# ─── 「何分ほどずらしますか？」への返事 ───


@pytest.mark.parametrize(
    "text, minutes",
    [
        ("30分です", 30),
        ("30分でお願いいたします", 30),
        ("30分ほどでお願いします", 30),
        ("30分くらいでお願いします", 30),
        ("えーと、30分くらいお願いできますか", 30),
        ("1時間で", 60),
        ("1時間半くらい", 90),
        ("1時間30分です", 90),
    ],
)
def test_the_answer_to_how_many_minutes_is_read_with_polite_endings(text, minutes):
    assert line._bare_shift_amount(text) == minutes


@pytest.mark.parametrize(
    "text",
    [
        "施術時間は30分で",
        "30分コースで",
        "30分でもだめですか？",
        "30分は無理です",
        "10分で着きます",
        "30分後に着きます",
        "30分遅れます",
        "15分か20分",
        "11時30分で",
        "了解です",
    ],
)
def test_treatment_minutes_arrival_and_two_amounts_are_not_the_answer(text):
    assert line._bare_shift_amount(text) is None


# ─── F12・A27：もっと早く／遅く ───


@pytest.mark.parametrize(
    "text, direction",
    [
        ("もっと早い時間に変えたいです", "earlier"),
        ("もう少し早めでお願いします", "earlier"),
        ("早めがいいです", "earlier"),
        ("もう少し早めたいです", "earlier"),
        ("もう少し遅い時間はありますか", "later"),
        ("もっと遅い時間がいいです", "later"),
        ("もう少し遅らせたいです", "later"),
        ("早めに行きます", None),
        ("もう少し遅れます", None),
        ("もう少し遅くなりそうです", None),
        ("もう少し早く着きそうです", None),
        ("なるべく早く行きます", None),
        ("遅い時間にすみません", None),
        ("了解です", None),
    ],
)
def test_earlier_or_later_is_read_from_the_words_alone(text, direction):
    assert line._relative_words_direction(text) == direction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, parse, earlier",
    [
        ("もう少し早めでお願いします", _change(constraints=["earlier"]), True),
        ("もう少し早めでお願いします", _change(), True),
        ("もっと早くしたいです", _change(constraints=["earlier"]), True),
        ("もう少し遅い時間はありますか", {**_change(constraints=["later"]), "intent": "question"}, False),
        ("もっと遅い時間がいいです", _OTHER, False),
    ],
)
async def test_a27_after_a_late_notice_offers_times_on_the_reservation_day(text, parse, earlier):
    """P32×A27：遅刻の案内のあとでも、予約の日の今より早い（遅い）空きを候補にする。了解で終えない・何分かを聞かない。"""
    async with clinic() as (sessions, ids):
        uid, own, day, sent = await _late_then(sessions, ids, text, parse)
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    reply = _text(sent)
    assert "お気をつけて" not in reply and "何分" not in reply, reply
    offered = _candidates(state)
    assert offered and len(offered) <= 3, reply
    assert all(c["date"] == day.isoformat() for c in offered), offered
    assert all((c["start"] < "11:00") if earlier else (c["start"] > "11:00") for c in offered), offered
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["もう少し早めでお願いします", "もう少し早めたいです", "もっと早くしたいです"])
async def test_a27_in_a_new_conversation_offers_earlier_times_instead_of_asking_minutes(text):
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])
        sent = await send(sessions, uid, text, _change(constraints=["earlier"]))
        state = await _live_state(sessions, uid)

    reply = _text(sent)
    assert "何分" not in reply, reply
    offered = _candidates(state)
    assert offered and all(c["date"] == day.isoformat() and c["start"] < "11:00" for c in offered), reply


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked, expected",
    [((), ["12:00", "13:00", "14:00"]), ((("12:30", "21:00"),), ["11:30"])],
)
async def test_f12_later_times_are_spaced_by_the_treatment_minutes_from_the_current_start(blocked, expected):
    """11:00〜60分の予約の「もっと遅い時間」：12:00・13:00・14:00。11:01 のような枠を案内しない。近い側しか無ければ、その枠。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])
        for start, end in blocked:
            await _block(sessions, ids["tokita"], day, start, end)
            await _block(sessions, ids["ueda"], day, start, end)
        if blocked:
            await _block(sessions, ids["ueda"], day, "09:00", "12:30")
        sent = await send(sessions, uid, "もっと遅い時間がいいです", _change(constraints=["later"]))
        state = await _live_state(sessions, uid)

    assert [c["start"] for c in _candidates(state)] == expected, _text(sent)


# ─── I4：遅刻の案内のあと、了解で終える文・終えない文 ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, parse",
    [
        ("早めに行きます", _OTHER),
        ("もう少し遅れます", _OTHER),
        ("10分で着きます", {**_OTHER, "duration_minutes": 10}),
        ("30分くらいで着きます", {**_OTHER, "duration_minutes": 30}),
        ("30分遅らせなくて大丈夫です", {**_OTHER, "duration_minutes": 30}),
        ("遅らせなくて大丈夫です", _OTHER),
        ("遅らせてしまいすみません", _OTHER),
        ("時田先生にもよろしくお伝えください", {**_OTHER, "practitioner": "時田"}),
        ("上田先生にもよろしくお伝えください", {**_OTHER, "practitioner": "上田"}),
        ("ずらさなくて大丈夫です", _OTHER),
        ("変更しなくていいです", _change()),
        ("変更は結構です", _change()),
        ("30分ずらさなくて大丈夫です", {**_OTHER, "duration_minutes": 30}),
        ("30分早く着きそうです", _OTHER),
        ("30分早めに行きます", _OTHER),
        ("10分ほど早く伺います", {**_OTHER, "duration_minutes": 10}),
    ],
)
async def test_i4_replies_that_wish_for_nothing_do_not_start_a_change(text, parse):
    async with clinic() as (sessions, ids):
        uid, own, day, sent = await _late_then(sessions, ids, text, parse)
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    reply = _text(sent)
    assert "よろしいですか" not in reply and "何分" not in reply and "ご希望" not in reply, reply
    assert state["mode"] != "autopilot_change_confirm"
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, start, end",
    [
        ("後ろに30分ずらしてください", "11:30", "12:30"),
        ("30分後にずらしたいです", "11:30", "12:30"),
        ("30分早く行ってもいいですか", "10:30", "11:30"),
    ],
)
async def test_f9_sliding_the_start_after_a_late_notice_keeps_the_treatment_minutes(text, start, end):
    """AI が 30分 を施術時間に読んでも、開始をずらす量として使う（F9「施術時間を30分にする、と読まない」）。"""
    async with clinic() as (sessions, ids):
        uid, own, day, sent = await _late_then(sessions, ids, text, _change(duration_minutes=30))
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert f"{start}〜{end}" in _text(sent), _text(sent)
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


@pytest.mark.parametrize(
    "text, minutes",
    [
        ("30分ずらしたいです", None),
        ("30分後ろにずらさなくて大丈夫です", None),
        ("14時の30分前にずらしてください", None),
        ("30分ずらして、施術は40分でお願いします", 40),
        ("30分でお願いします", 30),
    ],
)
def test_f9_the_amount_to_slide_is_never_the_treatment_minutes(text, minutes):
    parse = {"duration_minutes": 40 if minutes == 40 else 30}
    assert line._stated_change_minutes(text, parse) == minutes
    assert line._stated_duration(text, parse) == minutes


@pytest.mark.parametrize(
    "text, settled",
    [
        ("30分ずらしたいです", True),
        ("後ろに30分ずらしてください", True),
        ("30分ずらさなくて大丈夫です", False),
        ("やっぱりやめます", False),
    ],
)
def test_f9_sliding_while_a_change_is_open_is_settled_before_the_leaving_reading(text, settled):
    """変更の途中のずらす話は、会話をやめる読み取り（Gemini）に聞かない（F9・J33 と同じ道）。"""
    draft = {"autopilot_change_reservation_id": 1, "autopilot_change_opened_by": "late_notice"}
    assert line._settled_by_code_before_control(text, draft, "autopilot_change_datetime") is settled


@pytest.mark.asyncio
@pytest.mark.parametrize("late_first", [True, False])
@pytest.mark.parametrize("text", ["30分ずらしたいです", "予約を30分ずらしてもらえますか"])
async def test_f9_sliding_without_a_direction_is_never_read_as_the_treatment_minutes(late_first, text):
    """前か後ろかを言っていない。施術30分への変更（11:00〜11:30）の確認を出さず、時間を聞く。"""
    parse = _change(duration_minutes=30)
    async with clinic() as (sessions, ids):
        if late_first:
            uid, own, day, sent = await _late_then(sessions, ids, text, parse)
        else:
            day = _day()
            uid, patient_id, menus = await _usual_patient(sessions, ids)
            own = await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])
            sent = await send(sessions, uid, text, parse)
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    reply = _text(sent)
    assert state["mode"] == "autopilot_change_datetime", reply
    assert "11:30" not in reply and ("お時間" in reply or "どのようにご変更されますか" in reply), reply
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, parse, end",
    [
        ("40分コースでお願いします", _change(duration_minutes=40), "11:40"),
        ("40分で", _change(duration_minutes=40), "11:40"),
        ("半分でお願いします", _change(), "11:30"),
    ],
)
async def test_i4_the_treatment_minutes_after_a_late_notice_are_confirmed_with_the_start_unchanged(text, parse, end):
    """P32×A14・A59・A17（F6・F10）：開始はそのままで、施術時間だけを変える確認。"""
    async with clinic() as (sessions, ids):
        uid, own, day, sent = await _late_then(sessions, ids, text, parse)
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    reply = _text(sent)
    assert state["mode"] == "autopilot_change_confirm", reply
    assert f"11:00〜{end}" in reply, reply
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


@pytest.mark.asyncio
async def test_i4_naming_another_practitioner_after_a_late_notice_is_confirmed_with_the_time_unchanged():
    """P32×A20（F7）：今の予約の担当だけを変える確認。"""
    async with clinic() as (sessions, ids):
        uid, own, _day_, sent = await _late_then(sessions, ids, "上田先生がいい", _change(practitioner="上田"))
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    reply = _text(sent)
    assert state["mode"] == "autopilot_change_confirm", reply
    assert "上田" in reply and "11:00〜12:00" in reply, reply
    assert kept.practitioner_id == ids["tokita"], "確認の前に担当を変えない"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer, parse, start, end",
    [
        ("30分でお願いいたします", _change(duration_minutes=30), "11:30", "12:30"),
        ("施術時間は30分で", _change(duration_minutes=30), "11:00", "11:30"),
    ],
)
async def test_f9_the_answer_to_how_many_minutes_is_not_mixed_with_treatment_minutes(answer, parse, start, end):
    async with clinic() as (sessions, ids):
        uid, _own, _day_, _sent = await _late_then(sessions, ids, "やっぱり遅らせたいです", _change())
        answered = await send(sessions, uid, answer, parse)
        state = await _live_state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(answered)
    assert f"{start}〜{end}" in _text(answered), _text(answered)


@pytest.mark.asyncio
async def test_f9_two_amounts_are_asked_again_and_then_read():
    async with clinic() as (sessions, ids):
        uid, _own, _day_, _sent = await _late_then(sessions, ids, "やっぱり遅らせたいです", _change())
        again = await send(sessions, uid, "15分か20分", _change(duration_minutes=15))
        answered = await send(sessions, uid, "20分で", _change(duration_minutes=20))

    assert "何分" in _text(again), _text(again)
    assert "11:20〜12:20" in _text(answered), _text(answered)


@pytest.mark.asyncio
async def test_f9_the_direction_asked_is_used_only_for_the_next_message():
    """聞いた向きは次の1通だけ。ほかの話をはさんだあとの「30分」を、ずらす量に読まない。"""
    async with clinic() as (sessions, ids):
        uid, _own, _day_, _sent = await _late_then(sessions, ids, "やっぱり遅らせたいです", _change())
        asked = await _live_state(sessions, uid)
        await send(sessions, uid, "予約の変更のことで聞きたいです", _change())
        later = await _live_state(sessions, uid)

    assert asked["draft"].get("autopilot_change_shift_asked") == "later"
    assert not (later.get("draft") or {}).get("autopilot_change_shift_asked")


@pytest.mark.asyncio
async def test_f9_a_negated_shift_during_a_change_is_not_read_as_treatment_minutes():
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        await _reserve(sessions, patient_id, ids["tokita"], day, "11:00", 60, menus["muscle"])
        await send(sessions, uid, "予約を変更したいです", _change())
        sent = await send(sessions, uid, "30分遅らせなくて大丈夫です", _change(duration_minutes=30))
        state = await _live_state(sessions, uid)

    assert state["mode"] != "autopilot_change_confirm", _text(sent)


# ─── 会話をやめる読み取り（Gemini）より先に受ける文・受けない文 ───


@pytest.mark.parametrize(
    "text",
    ["やめます。また明日連絡します", "明日電話します", "明日考えます", "明日の都合を確認してまた連絡します", "明日家族に相談してみます"],
)
def test_a_day_for_contacting_is_not_the_day_wished_for(text):
    assert line._other_day_named(text, {"date": TOMORROW.isoformat()}, TODAY) is None


@pytest.mark.parametrize(
    "text",
    [
        "やっぱり明日にしてください",
        "明日でお願いします、確認お願いします",
        "明日の空きを確認してもらえますか",
        "明日にします。連絡ありがとうございます",
        "また明日お願いします",
        "明日に決めました",
    ],
)
def test_a_wished_day_with_a_word_like_confirm_is_still_the_day(text):
    assert line._other_day_named(text, None, TODAY) == TOMORROW


@pytest.mark.parametrize(
    "text, offset",
    [("明日は無理なので明後日でお願いします", 2), ("明日じゃなくて明後日で", 2), ("今日は無理なので明日で", 1)],
)
def test_a_day_that_is_refused_is_not_the_day_wished_for(text, offset):
    assert line._other_day_named(text, None, TODAY) == TODAY + timedelta(days=offset)


@pytest.mark.parametrize(
    "text, said",
    [
        ("今日は無理なので、明日の14時でお願いします", "14:00"),
        ("今日は仕事だから明日の14時で", "14:00"),
        ("明日の14時でお願いします。今日は仕事なので", "14:00"),
        ("明日の14時で", "14:00"),
        ("18時から予定があるので、やっぱり明日にしてください", None),
        ("18時から予定があるのでやっぱり明日で", None),
        ("今日の18時は無理です。明日で", None),
        ("やっぱり明日で", None),
    ],
)
def test_the_time_for_the_other_day_is_kept_apart_from_the_time_in_the_reason(text, said):
    """CD50・CD63。AI が時刻を読んでいても、頼んだ時刻として使うのは理由でない区切りに時刻があるときだけ。"""
    got = line._time_said_for_another_day(text, {"time": said or "18:00"})
    assert (got.strftime("%H:%M") if got else None) == said


@pytest.mark.asyncio
async def test_cd50_a_reason_and_a_new_time_in_one_message_go_straight_to_the_confirmation():
    """「今日は無理なので、明日の10時で」：言われた時刻を聞き直さず、おわび一言と確認。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "今日は無理なので、明日の10時でお願いします", _other_day(time="10:00")
        )
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_booking_confirm", _text(sent)
    assert _APOLOGY in _text(sent) and "10:00" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "また明日連絡します",
        "明日の都合を確認してまた連絡します",
        "今日は無理です、また今度にします",
        "今日はやめて、また連絡します",
        "今日は無理なので予約やめます",
    ],
)
async def test_a42_leaving_for_now_still_goes_through_the_abandon_reading(text):
    """A42「また連絡します」：「今日は無理」「明日」の言葉があっても、会話をやめる読み取りに聞く。何時から・何日かを聞き返さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        with _control(_ABANDON) as control:
            sent, _ = await _say_at(sessions, uid, _now(10, 16), text, _OTHER)
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    # 「また明日連絡します」だけの文は、読み取りに聞かずにプログラムが終える（正解 Q08）。どちらでも会話は終わる
    assert control.await_count == (0 if text == "また明日連絡します" else 1)
    assert "何時" not in _text(sent) and "何日" not in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle")
    assert _booked(rows, TODAY) == []


@pytest.mark.asyncio
async def test_a42_contact_tomorrow_is_not_answered_with_what_time_tomorrow_even_when_the_reading_says_continue():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        with _control(_CONTINUE):
            sent, _ = await _say_at(
                sessions, uid, _now(10, 16), "明日また連絡します", {**_OTHER, "date": TOMORROW.isoformat()}
            )

    assert "明日は何時" not in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text, offset", [("やっぱり12/24でお願いします", 2), ("木曜日でお願いします", 2)])
async def test_d19_a_date_or_weekday_read_as_restart_is_still_taken_by_the_code(text, offset):
    """A98「やっぱり12/18でお願いします」：「明日」以外の日の言い方でも、会話を最初からにしない。"""
    day = TODAY + timedelta(days=offset)
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        with _control(_RESTART) as control:
            sent, _ = await _say_at(sessions, uid, _now(10, 16), text, _other_day(day))
        state = await _state(sessions, uid)

    reply = _text(sent)
    assert control.await_count == 0
    assert _APOLOGY in reply and "何時" in reply, reply
    assert state["mode"] == "waiting_datetime" and state["draft"]["date"] == day.isoformat()


@pytest.mark.asyncio
async def test_next_week_read_as_restart_does_not_throw_the_talk_away():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        with _control(_RESTART) as control:
            await _say_at(sessions, uid, _now(10, 16), "来週にしてください", {"intent": "new", "has_reservation_intent": True})
        state = await _state(sessions, uid)

    assert control.await_count == 0
    assert state["mode"] not in (None, "idle"), state


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["最初からやり直して12/24で予約したいです", "12/24は無理なのでもういいです"])
async def test_starting_over_and_giving_up_still_go_through_the_reading(text):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _declined_today(sessions, ids, uid)
        with _control(_RESTART) as control:
            await _say_at(sessions, uid, _now(10, 16), text, _OTHER)

    assert control.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["やっぱり30分遅らせたいです", "やっぱり遅らせたいです"])
async def test_f9_shifting_during_a_change_is_taken_before_the_restart_reading(text):
    """変更の途中（遅刻の案内のあとも）の「やっぱり30分遅らせたい」を「最初からやり直す」と読まれても、会話を捨てない。"""
    async with clinic() as (sessions, ids):
        with _control(_RESTART) as control:
            uid, own, day, sent = await _late_then(sessions, ids, text)
        state = await _live_state(sessions, uid)
        kept = await _get(sessions, own)

    assert control.await_count == 0
    assert str(state["mode"]).startswith("autopilot_change_"), _text(sent)
    assert (kept.start_time, kept.end_time) == (_at(day, "11:00"), _at(day, "12:00"))


# ─── 変更先の今日が取れなかったあと（CD53・CD51・A99） ───


async def _change_to_today_refused(sessions, ids, *, any_slot: bool = True):
    """あさって 10:00 の予約を今日の15時へ、と頼んで取れなかった。any_slot なら上田の15:00 が候補に出ている。"""
    uid, patient_id, own, menus = await shorten._ready(sessions, ids, day=TODAY + timedelta(days=2))
    await _block(sessions, ids["tokita"], TODAY, "09:00", "21:00")
    if any_slot:
        await _block(sessions, ids["ueda"], TODAY, "09:00", "15:00")
        await _block(sessions, ids["ueda"], TODAY, "16:00", "21:00")
    else:
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
    sent, _ = await shorten._ask_today_3pm(sessions, uid)
    return uid, own, sent


def _start(reservation) -> str:
    return reservation.start_time.astimezone(JST).strftime("%m-%d %H:%M")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["今日は無理です", "今日はやめておきます"])
async def test_a99_declining_today_during_a_change_asks_which_day_and_never_the_cancellation(text):
    async with clinic() as (sessions, ids):
        uid, own, _sent = await _change_to_today_refused(sessions, ids)
        with _control(_ABANDON) as control:
            sent, _ = await _say_at(sessions, uid, _now(10, 16), text, {"intent": "cancel", "has_reservation_intent": False})
        state = await _state(sessions, uid)
        after, _ = await _say_at(
            sessions, uid, _now(10, 17), "明日の14時でお願いします", _change(date=TOMORROW.isoformat(), time="14:00")
        )
        confirm = await _state(sessions, uid)
        kept = await _get(sessions, own)

    reply = _text(sent)
    assert control.await_count == 0
    assert _CHANGE_APOLOGY in reply and "何日" in reply, reply
    assert "キャンセル" not in reply and "明日" not in reply, reply
    assert state["mode"] == "autopilot_change_datetime" and not _candidates(state)
    assert confirm["mode"] == "autopilot_change_confirm", _text(after)
    assert _CHANGE_APOLOGY not in _text(after), "おわびは1回"
    assert _start(kept) == "12-24 10:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("text, asks", [("今日は無理です", "何日"), ("やっぱり明日にしてください", "明日は何時")])
async def test_cd50_the_apology_is_not_repeated_right_after_the_no_slot_apology(text, asks):
    """今日は1枠も無いとおわびした直後の「今日は無理です」「やっぱり明日」では、おわびを重ねない（CD50）。"""
    async with clinic() as (sessions, ids):
        uid, _own, first = await _change_to_today_refused(sessions, ids, any_slot=False)
        parse = _change(date=TOMORROW.isoformat()) if "明日" in text else _change()
        sent, _ = await _say_at(sessions, uid, _now(10, 16), text, parse)

    assert "申し訳" in _text(first), _text(first)
    assert "申し訳" not in _text(sent) and asks in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_cd53_tomorrow_read_as_restart_during_a_change_is_taken_by_the_code():
    async with clinic() as (sessions, ids):
        uid, own, _sent = await _change_to_today_refused(sessions, ids)
        with _control(_RESTART) as control:
            sent, _ = await _say_at(
                sessions, uid, _now(10, 16), "やっぱり明日にしてください", _change(date=TOMORROW.isoformat())
            )
        state = await _state(sessions, uid)

    assert control.await_count == 0
    assert _CHANGE_APOLOGY in _text(sent) and "明日は何時" in _text(sent), _text(sent)
    assert state["draft"]["autopilot_change_reservation_id"] == own


@pytest.mark.asyncio
@pytest.mark.parametrize("already_apologized", [False, True])
@pytest.mark.parametrize("text, asks", [("今日は無理です", "何日"), ("やっぱり明日にしてください", "明日は何時")])
async def test_p31_after_the_shorter_plan_for_today_the_refusal_is_apologized_for_once(text, asks, already_apologized):
    """P31×A98・A99：今日15時が取れず「30分でもだめですか？」で今日の短縮の確認が出ているとき。取消にしない。
    おわびは会話の中で1回（CD50）。はじめに「本日はご案内できる枠がございません。申し訳ございません。」と伝えていれば重ねない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await shorten._ready(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "16:10")
        await _block(sessions, ids["tokita"], TODAY, "16:40", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00" if already_apologized else "15:00")
        if not already_apologized:
            await _block(sessions, ids["ueda"], TODAY, "17:00", "21:00")
        first, _ = await shorten._ask_today_3pm(sessions, uid)
        await _say_at(sessions, uid, _now(10, 16), "30分でもだめですか？", _change())
        before = await _state(sessions, uid)
        parse = _change(date=TOMORROW.isoformat()) if "明日" in text else {"intent": "cancel"}
        with _control(_ABANDON) as control:
            sent, _ = await _say_at(sessions, uid, _now(10, 17), text, parse)
        state = await _state(sessions, uid)
        kept = await _get(sessions, own)

    reply = _text(sent)
    assert before["mode"] == "autopilot_change_confirm", before
    assert control.await_count == 0
    assert ("申し訳" in _text(first)) is already_apologized, _text(first)
    assert (_CHANGE_APOLOGY in reply) is not already_apologized, reply
    assert asks in reply and "キャンセル" not in reply, reply
    assert state["mode"] == "autopilot_change_datetime" and not _candidates(state)
    assert not state["draft"].get("autopilot_change_start_time_iso"), "今日の短縮の案を持ち越さない（CD49）"
    assert _start(kept) == "12-23 10:00"


@pytest.mark.asyncio
async def test_a99_declining_a_today_that_was_available_is_accepted_without_an_apology():
    """今日の変更先が取れていた（確認が出ている）あとの「今日は無理です」：おわびせず何日かを聞く。取消と読まない（CD50・CD51）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await shorten._ready(sessions, ids, day=TODAY + timedelta(days=2))
        await shorten._ask_today_3pm(sessions, uid)
        before = await _state(sessions, uid)
        with _control(_ABANDON) as control:
            sent, _ = await _say_at(sessions, uid, _now(10, 16), "やっぱり今日は無理です", {"intent": "cancel"})
        state = await _state(sessions, uid)
        kept = await _get(sessions, own)

    reply = _text(sent)
    assert before["mode"] == "autopilot_change_confirm", before
    assert control.await_count == 0
    assert "申し訳" not in reply and "何日" in reply and "キャンセル" not in reply, reply
    assert state["mode"] == "autopilot_change_datetime"
    assert _start(kept) == "12-24 10:00"


@pytest.mark.asyncio
async def test_after_which_day_the_day_alone_is_answered_with_what_time_and_no_slots():
    """「何日に変更なさいますか？」→「明日で」→ 明日は何時からかを聞く。候補は勝手に出さず、おわびも重ねない（A98・CD50）。"""
    async with clinic() as (sessions, ids):
        uid, own, _sent = await _change_to_today_refused(sessions, ids)
        await _say_at(sessions, uid, _now(10, 16), "今日は無理です", _change())
        sent, _ = await _say_at(sessions, uid, _now(10, 17), "明日で", _change(date=TOMORROW.isoformat()))
        asked = await _state(sessions, uid)
        confirm, _ = await _say_at(sessions, uid, _now(10, 18), "14時で", _change(time="14:00"))
        state = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert "明日は何時" in _text(sent) and "申し訳" not in _text(sent), _text(sent)
    assert not _candidates(asked)
    assert state["mode"] == "autopilot_change_confirm", _text(confirm)
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{TOMORROW.isoformat()}T14:00")
    assert _start(kept) == "12-24 10:00"


@pytest.mark.asyncio
async def test_a_question_about_today_or_a_plain_cancellation_during_a_change_is_not_a_refusal_of_today():
    """「キャンセルで」とはっきり言われたら取消の確認へ。「今日は難しいですか？」は尋ねているだけ。"""
    async with clinic() as (sessions, ids):
        uid, own, _sent = await _change_to_today_refused(sessions, ids)
        asked, _ = await _say_at(sessions, uid, _now(10, 16), "今日は難しいですか？", {"intent": "question"})
        cancelled, _ = await _say_at(
            sessions, uid, _now(10, 17), "今日は厳しいですね。キャンセルでお願いします", {"intent": "cancel"}
        )
        state = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert "何日" not in _text(asked), _text(asked)
    assert state["mode"] == "autopilot_cancel_confirm", _text(cancelled)
    assert kept.status == "CONFIRMED" and _start(kept) == "12-24 10:00"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, asked",
    [("明日また連絡します", 0), ("明日の都合を確認してまた連絡します", 1)],  # 前は、プログラムが終える（正解 Q08）
)
async def test_a42_during_a_change_the_conversation_ends_and_the_booking_stays(text, asked):
    async with clinic() as (sessions, ids):
        uid, own, _sent = await _change_to_today_refused(sessions, ids)
        with _control(_ABANDON) as control:
            await _say_at(sessions, uid, _now(10, 16), text, _OTHER)
        state = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert control.await_count == asked
    assert state["mode"] in (None, "idle")
    assert _start(kept) == "12-24 10:00"


# ─── 新しい予約の途中 ───


@pytest.mark.asyncio
async def test_a_negated_shift_in_a_new_booking_does_not_change_the_minutes():
    """15:00〜60分の確認中の「30分遅らせなくて大丈夫です」：30分の施術時間とも、30分の後ろずらしとも読まない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        await _say_at(
            sessions, uid, _now(10, 16), "30分遅らせなくて大丈夫です", {"intent": "other", "duration_minutes": 30}
        )
        state = await _state(sessions, uid)

    draft = state.get("draft") or {}
    assert int(draft.get("duration_minutes") or 60) == 60, draft
    assert str(draft.get("time") or "15:00")[:5] == "15:00", draft
