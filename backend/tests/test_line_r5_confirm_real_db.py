"""LINE自動予約：確認（はい／いいえ）の骨格にいつも担当を入れる・確認と同じ内容の言い直しを分からない返事と数えない・
「13時で」を 13:30 の候補に当てない（正解 D13・X3・D8・Q30・D4・D10）。本物の PostgreSQL で固定する。

2026-12-20 の通しのテストで見つかった穴：
  1. 旅 J28：12/18 12:00〜12:40（担当: 時田・メニュー: 保険延長）の確認に「保険診療で40分に変えてください」と返すと、
     出し直した確認から担当が消えた（予約の控えには施術者の番号だけがあり、名前が入っていなかった）。
     続けて「やっぱり12時からにしたいです」と返すと、分からない返事が2回続いた扱いになり、やり直しの案内で終わった。
     どちらも、確認に出ている内容をそのまま言い直しただけの返事。
  2. 旅 S25：12:30・13:30・14:30 の候補に「13時でお願いします」と返すと、空いている 13:00 ではなく 13:30 の確認になった。

決めごと：
  - D13・X3・D8：予約を取る前に、日時と担当を復唱して確認する。確認の担当は、予約に使う施術者の番号から引く。
    「ご予約を確定しました」の文にも担当を入れる（Claude Code が決めたこと：D8 の「案内した枠と予約が同じ」を、本人が読んで確かめられる）
  - 確認と同じ値の言い直しは、分からない返事に数えず、同じ確認を出し直す（Claude Code が決めたこと。根拠は Q30・IN22：
    意味の分かる返事が来たら回数を0に戻す）。読み取れない文は今までどおり、1回目は出し直し・2回目でやり直しの案内（X4・I5）

AI の読み取りは、通しのテストで実際に返ってきた値（文に無い日付・分数・メニューを含む）をそのまま使う。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app.services import line_state, offered_slots
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _reserve, _set_usual, _setup
from tests.test_line_change_cancel_real_db import (
    _at,
    _buttons,
    _day,
    _patient,
    _reservation,
    _set_state,
    _state,
    clinic,
)
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import _new, _now, _press_at, _say_at, _start
from tests.test_line_same_day_lead_real_db import _state as _today_state
from tests.test_line_shorten_real_db import TOMORROW
from tests.test_line_today_options_real_db import _ask, _day_busy, _named, _other_day
from tests.test_line_today_options_real_db import _ready as _today_ready

_UNCLEAR = "autopilot_confirm_unclear"
_START_OVER = "最初からやり直してください"

# 患者がこの文で言っていないのに、AI が文脈から入れてくる値（旅 J28 の4通目で実際に返ってきた形）
_CARRIED = {
    "duration_minutes": 60,
    "menu_name": "マッスルセラピー",
    "menu_hint": "マッスルセラピー",
    "practitioner": "時田",
    "constraints": ["ref_practitioner:previous", "duration:60"],
}
# 意味の読み取れない返事
_NOISE = {"intent": "other", "has_reservation_intent": False, "confidence": "low"}


def _label(day: date) -> str:
    return f"{day.month}/{day.day}({'月火水木金土日'[day.weekday()]})"


def _today() -> str:
    return datetime.now(JST).date().isoformat()


async def _ready(sessions, ids) -> tuple[str, int, dict]:
    """前にマッスルセラピー60分（時田）で来た人。「いつもの」の登録は無い。"""
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    await _reserve(sessions, patient_id, ids["tokita"], _day(-14), "10:00", 60, menus["muscle"], menus["self_pay_color"])
    return uid, patient_id, menus


async def _confirm_extension_40(sessions, uid, day) -> list[dict]:
    """12:00〜12:40 時田 保険延長 の確認（はい／いいえ）まで進める。"""
    sent, _ = await say(
        sessions, uid, f"{day.month}/{day.day}の12時から院長先生で、保険診療で40分お願いします",
        {"intent": "new", "date": day.isoformat(), "time": "12:00", "duration_minutes": 40,
         "menu_name": "保険延長", "practitioner": "時田"},
    )
    assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _text(sent)
    return sent


def _assert_full_confirmation(sent, *, day, begin, finish, practitioner, menu) -> None:
    """確認の文に、日付・開始・終わり・担当・メニューがそろい、［はい］［いいえ］が付いている。"""
    text = _text(sent)
    for piece in (_label(day), begin, finish, practitioner, menu):
        assert piece in text, f"「{piece}」が無い: {text}"
    assert [b.get("label") for b in _buttons(sent)] == ["はい", "いいえ"], text


# ─── 1. 聞き直しの確認に、日時・担当・メニューがそろう（場面ごと） ───


@pytest.mark.asyncio
async def test_asking_again_about_a_new_booking_still_names_the_practitioner():
    """新しい予約の確認：意味の読み取れない返事には、日時・担当・メニューの入った同じ確認を1回だけ出し直し、2回目でやり直しの案内（X4）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, _ = await _ready(sessions, ids)
        first = await _confirm_extension_40(sessions, uid, day)
        again, _ = await say(sessions, uid, "ぬぬぬ", _NOISE)
        after_first = await _state(sessions, uid)
        last, _ = await say(sessions, uid, "ぬぬぬ", _NOISE)
        rows = await _reservations(sessions, patient_id)

    _assert_full_confirmation(first, day=day, begin="12:00", finish="12:40", practitioner="時田", menu="保険延長")
    _assert_full_confirmation(again, day=day, begin="12:00", finish="12:40", practitioner="時田", menu="保険延長")
    assert after_first["mode"] == "autopilot_booking_confirm"
    assert after_first["draft"].get(_UNCLEAR) == 1
    assert _START_OVER in _text(last), _text(last)
    assert len(rows) == 1, "確認の「はい」が無いのに予約ができた"


@pytest.mark.asyncio
async def test_the_name_in_the_confirmation_comes_from_the_practitioner_that_will_be_booked():
    """確認に出る担当は、これから予約を取る施術者の番号から引く（D8）。控えに別の人の名前が残っていても、そちらは出さない。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, _ = await _ready(sessions, ids)
        sent, _ = await say(
            sessions, uid, f"{day.month}/{day.day}の15時に上田先生でマッスルセラピー60分お願いします",
            {"intent": "new", "date": day.isoformat(), "time": "15:00", "duration_minutes": 60,
             "menu_name": "マッスルセラピー", "practitioner": "上田"},
        )
        async with sessions() as db:
            request_id = (await line_state.get_user_state(db, uid))["request_id"]
            await line_state.update_request(db, request_id, line_user_id=uid, practitioner_name="時田")
            await db.commit()
        again, _ = await say(sessions, uid, "ぬぬぬ", _NOISE)
        done, _ = await press(sessions, uid, again, "はい")
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST) == _at(day, "15:00")]

    assert "上田" in _text(sent)
    assert "上田" in _text(again) and "時田" not in _text(again), _text(again)
    assert [r.practitioner_id for r in booked] == [ids["ueda"]]
    assert "上田" in _text(done) and "時田" not in _text(done), _text(done)


@pytest.mark.asyncio
async def test_the_booked_message_names_the_practitioner():
    """「ご予約を確定しました」の文にも、日時・担当・メニューがそろう（Claude Code が決めたこと・D8）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, _ = await _ready(sessions, ids)
        first = await _confirm_extension_40(sessions, uid, day)
        done, _ = await press(sessions, uid, first, "はい")
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST) == _at(day, "12:00")]

    assert [r.practitioner_id for r in booked] == [ids["tokita"]]
    text = _text(done)
    for piece in ("12:00", "12:40", "時田", "保険延長"):
        assert piece in text, f"「{piece}」が無い: {text}"


async def _offer_and_pick(sessions, ids, day, uid, menus, index: int = 1) -> list[dict]:
    """10:00・11:00 の候補（マッスルセラピー60分・時田）を出してある所から、ボタンで選んで確認まで進める。"""
    await _show_offer(sessions, ids, day, uid, menus, ["10:00", "11:00"])
    offer = (await _state(sessions, uid))["draft"][offered_slots.DRAFT_KEY]
    buttons = [{"quickReply": {"items": offered_slots.quick_reply_items(offered_slots.from_draft({offered_slots.DRAFT_KEY: offer}))}}]
    label = _buttons(buttons)[index - 1]["label"]
    sent, _ = await press(sessions, uid, buttons, label)
    assert (await _state(sessions, uid))["mode"] == "autopilot_slot_confirm", _text(sent)
    return sent


async def _show_offer(sessions, ids, day, uid, menus, starts: list[str]) -> None:
    candidates = [
        {
            "date": day.isoformat(),
            "start": start,
            "end": (_at(day, start) + timedelta(minutes=60)).strftime("%H:%M"),
            "practitioner_id": ids["tokita"],
            "practitioner_name": "時田",
            "label": f"{_label(day)} {start}〜（担当: 時田）",
        }
        for start in starts
    ]
    await _set_state(sessions, uid, "adjusting", {
        **offered_slots.new_offer(candidates, 60).to_draft(),
        "date": day.isoformat(),
        "menu_id": menus["muscle"],
        "menu_name": "マッスルセラピー",
        "duration_minutes": 60,
        "practitioner_id": ids["tokita"],
        "practitioner_name": "時田",
        "menu_explicit": True,
    })


@pytest.mark.asyncio
async def test_asking_again_about_a_picked_candidate_still_names_everything():
    """候補の選択の確認（X3）：出し直した確認にも、日時・担当・メニューがそろう。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, menus = await _ready(sessions, ids)
        first = await _offer_and_pick(sessions, ids, day, uid, menus)
        again, _ = await say(sessions, uid, "ぬぬぬ", _NOISE)
        state = await _state(sessions, uid)

    for sent in (first, again):
        _assert_full_confirmation(sent, day=day, begin="10:00", finish="11:00", practitioner="時田", menu="マッスルセラピー")
    assert state["mode"] == "autopilot_slot_confirm"
    assert state["draft"].get(_UNCLEAR) == 1


@pytest.mark.asyncio
async def test_asking_again_about_the_usual_still_names_menu_minutes_and_practitioner():
    """いつもの の確認（日時はまだ聞いていない）：出し直しても、メニュー・分数・担当がそろう。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _set_usual(sessions, patient_id, menus["muscle"], 60, ids["tokita"])
        first, _ = await say(sessions, uid, "予約したいです", {"intent": "new"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual", _text(first)
        again, _ = await say(sessions, uid, "ぬぬぬ", _NOISE)
        state = await _state(sessions, uid)

    for sent in (first, again):
        for piece in ("マッスルセラピー", "60分", "時田"):
            assert piece in _text(sent), _text(sent)
        assert [b.get("label") for b in _buttons(sent)] == ["はい", "いいえ"]
    assert state["mode"] == "autopilot_confirm_usual"


async def _change_to_16(sessions, uid, patient_id, ids, menus, day) -> tuple[int, list[dict]]:
    """13:00〜14:00（時田・マッスルセラピー）の予約を 16:00 へ動かす確認まで進める。"""
    own = await _reserve(sessions, patient_id, ids["tokita"], day, "13:00", 60, menus["muscle"], menus["self_pay_color"])
    await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
    sent, _ = await say(sessions, uid, "16時に変更してください", {"intent": "change", "date": day.isoformat(), "time": "16:00"})
    assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
    return own, sent


@pytest.mark.asyncio
async def test_the_change_confirmation_names_practitioner_and_menu_each_time():
    """変更の確認：1回目も出し直しも、新しい日時・担当・メニュー・元の日時（CD55）がそろう。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own, first = await _change_to_16(sessions, uid, patient_id, ids, menus, day)
        again, _ = await say(sessions, uid, "ぬぬぬ", _NOISE)
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    for sent in (first, again):
        _assert_full_confirmation(sent, day=day, begin="16:00", finish="17:00", practitioner="時田", menu="マッスルセラピー")
        assert "13:00〜14:00" in _text(sent), f"元の日時が無い（CD55）: {_text(sent)}"
    assert state["draft"].get(_UNCLEAR) == 1
    assert untouched.start_time.astimezone(JST) == _at(day, "13:00")


@pytest.mark.asyncio
async def test_a_homepage_reservation_does_not_show_its_entry_point_as_a_menu():
    """ホームページから入った予約の変更：「ホームページ」は予約の入り口で、患者さんが選ぶメニューではない（C14）。確認に出さない。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "13:00", 60, menus["homepage"], menus["new_color"])
        await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        sent, _ = await say(sessions, uid, "16時に変更してください", {"intent": "change", "date": day.isoformat(), "time": "16:00"})

    assert "16:00" in _text(sent) and "時田" in _text(sent)
    assert "ホームページ" not in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_asking_again_whether_to_keep_the_reservation_shows_the_reservation():
    """「今のご予約と同じ内容です。このままでよろしいですか」（F8）の出し直しにも、今の予約の日時・担当・メニューがそろう。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["ueda"], day, "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        first, _ = await say(sessions, uid, "13時に変更してください", {"intent": "change", "date": day.isoformat(), "time": "13:00"})
        assert (await _state(sessions, uid))["draft"].get("autopilot_change_same") is True, _text(first)
        again, _ = await say(sessions, uid, "ぬぬぬ", _NOISE)

    for sent in (first, again):
        _assert_full_confirmation(sent, day=day, begin="13:00", finish="14:00", practitioner="上田", menu="マッスルセラピー")
        assert "このまま" in _text(sent)


# ─── 2. 確認と同じ内容の言い直しは、分からない返事に数えない（J28） ───


@pytest.mark.asyncio
async def test_repeating_what_the_confirmation_already_says_gets_the_same_confirmation_again():
    """旅 J28：12:00〜12:40 時田 保険延長 の確認に「保険診療で40分に変えてください」「やっぱり12時からにしたいです」。
    どちらも確認と同じ内容（保険診療で40分＝保険延長40分・C17）。やり直しの案内にせず、同じ確認を出し直し、「はい」で予約になる。
    AI が文に無い今日の日付・60分・マッスルセラピーを返しても、確認の中身は動かさない（E4）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        await _confirm_extension_40(sessions, uid, day)
        second, _ = await say(
            sessions, uid, "保険診療で40分に変えてください",
            {"intent": "change", "duration_minutes": 40, "menu_name": "保険延長", "menu_hint": "保険延長",
             "practitioner": "時田", "constraints": ["duration:40"], "polarity": "affirmative"},
        )
        after_second = await _state(sessions, uid)
        third, _ = await say(
            sessions, uid, "やっぱり12時からにしたいです",
            {"intent": "change", "date": _today(), "time": "12:00", "polarity": "affirmative", **_CARRIED},
        )
        after_third = await _state(sessions, uid)
        before_yes = await _reservations(sessions, patient_id)
        done, _ = await press(sessions, uid, third, "はい")
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST) == _at(day, "12:00")]

    for sent in (second, third):
        assert _START_OVER not in _text(sent), _text(sent)
        _assert_full_confirmation(sent, day=day, begin="12:00", finish="12:40", practitioner="時田", menu="保険延長")
    for state in (after_second, after_third):
        assert state["mode"] == "autopilot_booking_confirm"
        assert not state["draft"].get(_UNCLEAR), state["draft"].get(_UNCLEAR)
    assert len(before_yes) == 1, "確認の「はい」が無いのに予約ができた"
    assert len(booked) == 1
    assert (booked[0].menu_id, booked[0].practitioner_id) == (menus["extension"], ids["tokita"])
    assert booked[0].end_time - booked[0].start_time == timedelta(minutes=40)
    assert "時田" in _text(done)


def _same_values(day: date) -> list:
    """確認（12:00〜12:40 時田 保険延長）と同じ値だけを言う返事。1つずつの項目と、組み合わせ。"""
    label = f"{day.month}/{day.day}"
    return [
        ("やっぱり12時からにしたいです", {"time": "12:00", "date": _today(), **_CARRIED}),
        (f"{label}がいいんですが", {"date": day.isoformat(), **_CARRIED}),
        ("施術は40分ですよね", {"duration_minutes": 40}),
        ("保険延長なんですが", {"menu_name": "保険延長", "menu_hint": "保険延長"}),
        ("院長先生がいいです", {"practitioner": "時田", "polarity": "affirmative"}),
        (f"{label}の12時に保険診療で40分なんですが",
         {"date": day.isoformat(), "time": "12:00", "duration_minutes": 40, "menu_name": "保険診療", "menu_hint": "保険診療"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", range(6), ids=["time", "date", "minutes", "menu", "practitioner", "all"])
async def test_each_item_said_again_with_the_same_value_resets_the_count(which):
    """日付・時刻・施術時間・メニュー・担当のどれを同じ値で言い直しても、数えない。前に1回数えていても0に戻す（Q30）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _confirm_extension_40(sessions, uid, day)
        await say(sessions, uid, "ぬぬぬ", _NOISE)  # 1回目の分からない返事
        assert (await _state(sessions, uid))["draft"].get(_UNCLEAR) == 1
        text, parse = _same_values(day)[which]
        sent, _ = await say(sessions, uid, text, {"intent": "new", **parse})
        state = await _state(sessions, uid)

    assert _START_OVER not in _text(sent), _text(sent)
    _assert_full_confirmation(sent, day=day, begin="12:00", finish="12:40", practitioner="時田", menu="保険延長")
    assert state["mode"] == "autopilot_booking_confirm"
    assert state["draft"].get(_UNCLEAR) == 0


@pytest.mark.asyncio
async def test_a_value_the_patient_did_not_say_does_not_reset_the_count():
    """意味の読み取れない文に、AI が確認と同じ値（12:00・40分・時田）を入れてきても、言い直しとは数えない（B2）。2回目でやり直しの案内。"""
    parse = {**_NOISE, "date": None, "time": "12:00", "duration_minutes": 40, "practitioner": "時田"}
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _confirm_extension_40(sessions, uid, day)
        await say(sessions, uid, "ぬぬぬ", parse)
        after_first = await _state(sessions, uid)
        last, _ = await say(sessions, uid, "ぬぬぬ", parse)

    assert after_first["draft"].get(_UNCLEAR) == 1
    assert _START_OVER in _text(last), _text(last)


@pytest.mark.asyncio
async def test_a_different_value_is_still_searched_again():
    """違う値の言い直し（「13時にしたいです」）は、今までどおり探し直して新しい確認を出す（C17・C8）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _confirm_extension_40(sessions, uid, day)
        sent, _ = await say(sessions, uid, "やっぱり13時からにしたいです", {"intent": "new", "time": "13:00"})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_booking_confirm"
    _assert_full_confirmation(sent, day=day, begin="13:00", finish="13:40", practitioner="時田", menu="保険延長")


@pytest.mark.asyncio
async def test_repeating_the_picked_candidate_is_not_counted():
    """候補を選んだあとの確認（10:00〜11:00 時田）に、同じ時刻・同じ分数を2回言い直しても、同じ確認が出て、「はい」で予約になる。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        await _offer_and_pick(sessions, ids, day, uid, menus)
        second, _ = await say(sessions, uid, "やっぱり10時からにしたいです",
                              {"intent": "new", "date": _today(), "time": "10:00", **_CARRIED})
        third, _ = await say(sessions, uid, "マッスルセラピーの60分なんですが", {"intent": "new", **_CARRIED})
        state = await _state(sessions, uid)
        await press(sessions, uid, third, "はい")
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST) == _at(day, "10:00")]

    for sent in (second, third):
        _assert_full_confirmation(sent, day=day, begin="10:00", finish="11:00", practitioner="時田", menu="マッスルセラピー")
    assert state["mode"] == "autopilot_slot_confirm"
    assert not state["draft"].get(_UNCLEAR)
    assert len(booked) == 1


@pytest.mark.asyncio
async def test_repeating_the_new_time_of_a_change_is_not_counted():
    """変更の確認（16:00〜17:00）に「16時がいいんですが」を2回：同じ確認が出て、予約は「はい」まで動かない。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own, _first = await _change_to_16(sessions, uid, patient_id, ids, menus, day)
        replies = [
            (await say(sessions, uid, "16時がいいんですが", {"intent": "change", "date": _today(), "time": "16:00", **_CARRIED}))[0]
            for _ in range(2)
        ]
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)
        await press(sessions, uid, replies[-1], "はい")
        moved = await _reservation(sessions, own)

    for sent in replies:
        assert _START_OVER not in _text(sent), _text(sent)
        _assert_full_confirmation(sent, day=day, begin="16:00", finish="17:00", practitioner="時田", menu="マッスルセラピー")
    assert state["mode"] == "autopilot_change_confirm"
    assert not state["draft"].get(_UNCLEAR)
    assert untouched.start_time.astimezone(JST) == _at(day, "13:00")
    assert moved.start_time.astimezone(JST) == _at(day, "16:00")


@pytest.mark.asyncio
async def test_repeating_the_current_time_while_asked_to_keep_it_is_not_counted():
    """「このままでよろしいですか」（F8）に「13時がいいんですが」を2回：同じ確認が出る。やり直しの案内にしない。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["ueda"], day, "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        await say(sessions, uid, "13時に変更してください", {"intent": "change", "date": day.isoformat(), "time": "13:00"})
        replies = [
            (await say(sessions, uid, "13時がいいんですが", {"intent": "change", "time": "13:00"}))[0]
            for _ in range(2)
        ]
        state = await _state(sessions, uid)

    for sent in replies:
        assert _START_OVER not in _text(sent), _text(sent)
        _assert_full_confirmation(sent, day=day, begin="13:00", finish="14:00", practitioner="上田", menu="マッスルセラピー")
    assert state["mode"] == "autopilot_change_confirm"


@pytest.mark.asyncio
async def test_repeating_the_reservation_to_cancel_is_not_counted_and_does_not_cancel():
    """取り消しの確認に、その予約の日時だけを2回言い直す：同じ確認を出し直す。取り消しは「はい」まで行わない。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _set_state(sessions, uid, "autopilot_cancel_confirm", {"autopilot_cancel_reservation_id": own})
        replies = [
            (await say(sessions, uid, f"{day.month}/{day.day}の13時の予約なんですが",
                       {"intent": "other", "date": day.isoformat(), "time": "13:00"}))[0]
            for _ in range(2)
        ]
        state = await _state(sessions, uid)
        row = await _reservation(sessions, own)

    for sent in replies:
        assert _START_OVER not in _text(sent), _text(sent)
        assert f"{day.strftime('%Y/%m/%d')} 13:00" in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_cancel_confirm"
    assert row.status == "CONFIRMED"


@pytest.mark.asyncio
async def test_repeating_the_usual_menu_is_not_counted():
    """いつもの（マッスルセラピー60分）の確認に、同じメニューを2回言い直す：同じ確認を出し直す。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _set_usual(sessions, patient_id, menus["muscle"], 60, ids["tokita"])
        await say(sessions, uid, "予約したいです", {"intent": "new"})
        replies = [
            (await say(sessions, uid, "マッスルのやつなんですが",
                       {"intent": "new", "menu_name": "マッスルセラピー", "menu_hint": "マッスルセラピー"}))[0]
            for _ in range(2)
        ]
        state = await _state(sessions, uid)

    for sent in replies:
        assert _START_OVER not in _text(sent), _text(sent)
        for piece in ("マッスルセラピー", "60分", "時田"):
            assert piece in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_confirm_usual"
    assert not state["draft"].get(_UNCLEAR)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,parse", [
    ("12時は予定があるので", {"time": "12:00"}),
    ("自費の40分なんですが", {"duration_minutes": 40}),
    ("12時はちょっと", {"time": "12:00"}),
    ("12時に間に合わないかもです", {"time": "12:00"}),
    ("12時からずらしたいです", {"time": "12:00"}),
    ("12時を変更したいです", {"time": "12:00"}),
    ("12時はキャンセルで", {"time": "12:00"}),
    ("12時から山田先生なんですが", {"time": "12:00", "practitioner": "山田"}),
], ids=["reason", "other-side-menu", "not-quite", "cannot-make-it", "move", "change", "call-off", "unknown-practitioner"])
async def test_a_reply_that_disagrees_is_not_taken_as_the_same_wish(text, parse):
    """同じ数字が入っていても、断る理由（「12時は予定があるので」）・別のメニュー（自費）・その時刻から離れたい文
    （「12時からずらしたいです」）・表に無い担当の名前は、同じ内容の言い直しではない。
    回数を0に戻さない（戻すと、合っていない確認を何度でも出し続ける）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _confirm_extension_40(sessions, uid, day)
        await say(sessions, uid, text, {"intent": "other", "has_reservation_intent": False, **parse})
        state = await _state(sessions, uid)

    assert state["mode"] != "autopilot_booking_confirm" or state["draft"].get(_UNCLEAR) == 1, state["draft"].get(_UNCLEAR)


# ─── 3. 「13時で」を 13:30 の候補に当てない（S25） ───


@pytest.mark.asyncio
async def test_13_oclock_among_half_hour_candidates_is_answered_with_13_00():
    """旅 S25：12:30・13:30・14:30 の候補に「13時でお願いします」。空いている 13:00 を案内し（D4・D10）、選ぶと 13:00 の確認になる。
    AI が文に無い別の日を返しても、話していた日のまま（E4）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        await _show_offer(sessions, ids, day, uid, menus, ["12:30", "13:30", "14:30"])
        sent, _ = await say(sessions, uid, "13時でお願いします",
                            {"intent": "new", "date": _today(), "time": "13:00", "polarity": "affirmative", **_CARRIED})
        state = await _state(sessions, uid)
        if state["mode"] == "adjusting":
            top = _buttons(sent)[0]["label"]
            assert "13:00" in top, _text(sent)
            sent, _ = await press(sessions, uid, sent, top)
        _assert_full_confirmation(sent, day=day, begin="13:00", finish="14:00", practitioner="時田", menu="マッスルセラピー")
        await press(sessions, uid, sent, "はい")
        booked = [r for r in await _reservations(sessions, patient_id) if r.start_time.astimezone(JST).date() == day]

    assert "空きがございません" not in _text(sent)
    assert [r.start_time.astimezone(JST) for r in booked] == [_at(day, "13:00")]


@pytest.mark.asyncio
async def test_13_30_said_in_words_still_picks_the_half_hour_candidate():
    """「13時半でお願いします」は 13:30 の候補を選んだ答え（今までどおり）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, menus = await _ready(sessions, ids)
        await _show_offer(sessions, ids, day, uid, menus, ["12:30", "13:30", "14:30"])
        sent, _ = await say(sessions, uid, "13時半でお願いします", {"intent": "new", "time": "13:30", "polarity": "affirmative"})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_slot_confirm"
    _assert_full_confirmation(sent, day=day, begin="13:30", finish="14:30", practitioner="時田", menu="マッスルセラピー")


@pytest.mark.asyncio
async def test_13_oclock_among_half_hour_change_candidates_moves_to_13_00():
    """変更の候補（12:30・13:30・14:30）への「13時でお願いします」も同じ。空いている 13:00 へ動かす確認になる。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "17:00", 60, menus["muscle"], menus["self_pay_color"])
        await _show_offer(sessions, ids, day, uid, menus, ["12:30", "13:30", "14:30"])
        await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        sent, _ = await say(sessions, uid, "13時でお願いします",
                            {"intent": "change", "date": _today(), "time": "13:00", "polarity": "affirmative", **_CARRIED})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert state["draft"]["autopilot_change_start_time_iso"].startswith(f"{day.isoformat()}T13:00")
    _assert_full_confirmation(sent, day=day, begin="13:00", finish="14:00", practitioner="時田", menu="マッスルセラピー")


@pytest.mark.asyncio
async def test_13_oclock_is_not_silently_moved_when_13_00_is_taken():
    """13:00 が埋まっているときの「13時で」：13:30 を選んだことにせず、空いていないと伝えて近い枠を出す（D14）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, _patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, None, ids["tokita"], day, "13:00", 30)
        await _show_offer(sessions, ids, day, uid, menus, ["12:00", "13:30", "14:30"])
        sent, _ = await say(sessions, uid, "13時でお願いします",
                            {"intent": "new", "date": _today(), "time": "13:00", "polarity": "affirmative", **_CARRIED})
        state = await _state(sessions, uid)

    assert state["mode"] == "adjusting", _text(sent)
    assert "13:00" in _text(sent), _text(sent)
    assert _buttons(sent), "近い枠のボタンが無い"


# ─── 4. ほかの道から出た確認・再案内にも担当が入る ───


@pytest.mark.asyncio
async def test_the_confirmation_for_another_day_after_today_is_repeated_with_the_practitioner():
    """今日が取れず「やっぱり明日の10時に」（D19・CD50）で出した確認も、出し直しに担当が入る。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _today_ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("18:00", "19:00"))
        await _day_busy(sessions, ids["ueda"])
        await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _named("15:00"))
        first, _ = await _say_at(sessions, uid, _now(10, 16), "やっぱり明日の10時にしてください", _other_day(time="10:00"))
        assert (await _today_state(sessions, uid))["mode"] == "autopilot_booking_confirm", _text(first)
        again, _ = await _say_at(sessions, uid, _now(10, 17), "ぬぬぬ", _NOISE)

    for sent in (first, again):
        _assert_full_confirmation(sent, day=TOMORROW, begin="10:00", finish="11:00", practitioner="時田", menu="マッスルセラピー")


@pytest.mark.asyncio
async def test_the_new_offer_after_the_lead_passed_names_the_practitioner():
    """「はい」が案内した開始のあとに届いたときの案内し直し（CD29）にも、担当が入る。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の10時30分でお願いします", _new("10:30"))
        later, _ = await _press_at(sessions, uid, _now(10, 31), sent, "はい")

    assert "お時間が近くなりました" in _text(later), _text(later)
    assert "時田" in _text(later), _text(later)
