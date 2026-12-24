"""LINE自動予約：メニューの上限より長い施術時間を言われたとき（旅 J91）を、本物の PostgreSQL で固定する。

決めごと（docs/line-autopilot/03_場面と言い方の正誤表.md の Q11・Q30・A16・A17）：
  - どの場面でも、そのメニューの上限を伝えて言い直してもらい、いまの質問・確認・候補・一覧を続ける。予約は作らない・動かさない
  - 黙って上限に縮めない。超えた分数は覚えない（同じ文で言われた日時・担当・メニューは覚える）。「倍で」で超えるときも同じ
  - 同じことが2回続いたら、上限を伝えたうえで医院への電話を案内する（分からない返事の数とは別に数える）
  - 施術時間が決まっているメニューは、その分数での案内だと伝える（CD44 と同じ言い方）

「いま」は 2026-12-22(火)。AI の読み取りは固定（Gemini は呼ばない）。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.api.line import _extract_duration_minutes
from app.models.menu import Menu
from app.models.patient import Patient
from app.services.spoken_minutes import asked_lengths, without_lengths
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _get, _reserve
from tests.test_line_change_cancel_real_db import _buttons, _patient, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import (
    TODAY,
    YES,
    _new,
    _now,
    _press_at,
    _say_at,
    _set_state_at,
    _start,
    _state,
)

TOMORROW = TODAY + timedelta(days=1)
LIMIT = "120分まで"
ASKS_MINUTES = "何分をご希望ですか"
CALL_US = "医院に直接お電話ください"
AT = _now(10, 15)
#: 分数だけを言った文の読み取り（日時は AI も返さない）
ONLY_MINUTES = {"intent": "new", "date": None, "time": None, "menu_name": None, "practitioner": None}


def _three_hours(**extra) -> dict:
    return {**ONLY_MINUTES, "duration_minutes": 180, **extra}


def _tomorrow(hhmm: str, **extra) -> dict:
    return _new(hhmm, date=TOMORROW.isoformat(), **extra)


async def _usual(sessions, patient_id, menus, minutes=60, practitioner_id=None):
    async with sessions() as db:
        patient = await db.get(Patient, patient_id)
        patient.default_menu_id = menus["muscle"]
        patient.default_duration = minutes
        if practitioner_id:
            patient.preferred_practitioner_id = practitioner_id
        await db.commit()


def _future(rows):
    return [r for r in rows if r.start_time.astimezone(JST).date() >= TODAY]


def _minutes(row) -> int:
    return int((row.end_time - row.start_time).total_seconds() // 60)


def _heard(state: dict) -> dict:
    """下書きのうち、患者さんから聞いた中身（返事の回数を数える印は除く）。"""
    return {k: v for k, v in state["draft"].items() if "unclear" not in k and k != "autopilot_over_limit_count"}


def _long_minutes_left(draft: dict) -> list[str]:
    return [key for key, value in draft.items() if "duration" in key and value and int(value) > 120]


# ─── 分数の読み取り（プログラム） ───


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("3時間でお願いします", 180),
        ("2時間半でお願いします", 150),
        ("2時間半", 150),
        ("３時間お願いします", 180),
        ("三時間でお願いしたいです", 180),
        ("1.5時間で", 90),
        ("1時間30分でお願いします", 90),
        ("180分で", 180),
        ("300分お願いします", 300),
        ("明日の15時から3時間で", 180),
        ("3時間コースってありますか？", 180),
        ("3時間にしてほしいです", 180),
        ("施術時間を2時間半に変更したいです", 150),
        ("3時間くらいでお願いできますか", 180),
        ("3時間ほど予約したいです", 180),
        ("3時間は可能ですか", 180),
        ("3時間は無理ですか", 180),
        ("3時間はだめでしょうか", 180),
        ("3時間、お願いします", 180),
        ("明日の15時、2時間、院長先生で", 120),
        ("2時間、予約したいです。明日の15時で", 120),
        ("2時間で院長先生にお願いします", 120),
        ("いつも通り2時間で", 120),
        ("1月1日2時間でお願いします", 120),
        ("駐車場はありますか？3時間でお願いします", 180),
    ],
)
def test_the_asked_length_is_read_by_the_program(text, minutes):
    assert asked_lengths(text) == [minutes]


@pytest.mark.parametrize(
    "text",
    [
        "昨日3時間しか寝てなくて",
        "3時間後でお願いします",
        "3時間前に連絡しました",
        "15時30分でお願いします",
        "24時間受け付けていますか",
        "仕事が3時間で終わるので",
        "3時間遅らせたいです",
        "3時間早めてください",
        "車で3時間かかるので",
        "3時間ごとに痛みます",
        "営業時間は何時までですか",
        "13時で",
        "3日間続けて行きたい",
        # 仕事・症状の説明。施術の長さにすると、頼まれていない長さで予約が入る
        "毎日2時間、立ち仕事なので腰が痛いです。明後日の15時で",
        "明日の15時、毎日8時間、座りっぱなしなので予約したいです",
        "1日8時間、パソコン作業で肩がこってます。明日の15時でお願いします",
        "一日に10時間、立っているので予約したいです",
        "昨日は3時間、草むしりをして腰が痛いです",
        # 仕事が終わるまで・着くまで
        "明後日の15時で。あと2時間で仕事が終わります",
        "2時間でお昼休みが終わるので",
        "あと1時間で家を出ます",
        # 断り・別の話
        "3時間は無理です",
        "3時間はだめなので、明日でお願いします",
        "駐車場は3時間大丈夫ですか",
        "駐車場は2時間でいくらですか",
    ],
)
def test_other_hours_are_not_a_wish_for_a_length(text):
    assert asked_lengths(text) == []


@pytest.mark.parametrize(
    ("text", "minutes"),
    [("1時間半で", 90), ("1時間30分でお願いします", 90), ("1時間で", 60), ("2時間で", 120), ("300分", None), ("10時30分に予約", None)],
)
def test_hours_and_minutes_are_added_up(text, minutes):
    """「1時間30分」が 30 と読まれていた（ERRORS.md 2026-09-08）。"""
    assert _extract_duration_minutes(text) == minutes


@pytest.mark.parametrize(
    ("text", "rest"),
    [
        ("明日の15時から3時間でお願いします", "明日の15時からお願いします"),
        ("院長先生に2時間半くらいでお願いしたい", "院長先生にお願いしたい"),
        ("3時間か、だめなら2時間で", "か、だめなら2時間で"),
    ],
)
def test_only_the_too_long_length_is_taken_out(text, rest):
    assert without_lengths(text, longer_than=120) == rest


# ─── 何も進んでいない場面 ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "time"), [("2時間後でお願いします", "17:00"), ("1時間後にしてください", "16:00"), ("30分後にできますか", "15:30"), ("1時間前でお願いします", "14:00")]
)
async def test_so_many_hours_later_is_a_new_time_not_a_length(text, time):
    """確認の途中の「2時間後で」は時刻の言い直し。長さと読み分けたうえで、読み取った時刻の確認を出す（元の時刻の確認を黙って出し直さない）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _reach("booking_confirm", sessions, ids, uid, patient_id, menus)
        sent, _ = await _say_at(sessions, uid, AT, text, _new(time, menu_name=None, practitioner=None, date=None))
        rows = _future(await _reservations(sessions, patient_id))

    assert time in _text(sent) and "15:00〜" not in _text(sent) and LIMIT not in _text(sent), _text(sent)
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "毎日2時間、立ち仕事なので腰が痛いです。明後日の15時でお願いします",
        "明後日の15時でお願いします。あと2時間で仕事が終わります",
        "毎日8時間、座り仕事です。明後日の15時でお願いします",
        "明後日の15時でお願いします。3時間は無理です",
    ],
)
async def test_hours_of_work_do_not_become_the_length_of_the_booking(text):
    """仕事の時間を施術の長さにしない。頼まれていない120分の予約も、頼まれていない上限の案内も出さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _usual(sessions, patient_id, menus, practitioner_id=ids["tokita"])
        day = (TODAY + timedelta(days=2)).isoformat()
        sent, _ = await _say_at(sessions, uid, AT, text, {**_tomorrow("15:00", menu_name=None, practitioner=None), "date": day})
        said = _text(sent)
        for _ in range(3):
            if not any((button.get("label") or "") == "はい" for button in _buttons(sent)):
                break
            sent, _ = await _press_at(sessions, uid, AT, sent, "はい")
        rows = _future(await _reservations(sessions, patient_id))

    assert LIMIT not in said, said
    assert [(r.start_time.astimezone(JST).strftime("%m-%d %H:%M"), _minutes(r)) for r in rows] == [("12-24 15:00", 60)], said


@pytest.mark.asyncio
async def test_too_long_with_a_time_tells_the_limit_and_asks_again_then_books_the_restated_length():
    """旅 J91：「明日の15時から3時間で」→ 上限を伝えて何分か聞く → 「じゃあ60分で」→ 15:00 の60分の予約1件。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _usual(sessions, patient_id, menus, practitioner_id=ids["tokita"])
        asked, _ = await _say_at(
            sessions, uid, AT, "明日の15時から3時間でお願いします",
            {**_tomorrow("15:00", menu_name=None, practitioner=None), "duration_minutes": 180},
        )
        state = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, AT, "じゃあ60分で", {**ONLY_MINUTES, "duration_minutes": 60})
        texts = [_text(sent)]
        for _ in range(3):
            if not any((button.get("label") or "") == "はい" for button in _buttons(sent)):
                break
            sent, _ = await _press_at(sessions, uid, AT, sent, "はい")
            texts.append(_text(sent))
        rows = _future(await _reservations(sessions, patient_id))

    assert LIMIT in _text(asked) and ASKS_MINUTES in _text(asked), _text(asked)
    assert CALL_US not in _text(asked), "1回目から電話だけに回した: " + _text(asked)
    assert state["mode"] == "waiting_time_duration", state["mode"]
    assert (state["draft"].get("date"), state["draft"].get("time")) == (TOMORROW.isoformat(), "15:00"), state["draft"]
    assert not _long_minutes_left(state["draft"]), state["draft"]
    assert any("15:00" in text for text in texts), texts
    assert [(r.start_time.astimezone(JST).strftime("%m-%d %H:%M"), _minutes(r)) for r in rows] == [("12-23 15:00", 60)], texts


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["3時間でお願いします", "2時間半で予約したいです", "180分でお願いしたいです", "300分で"])
@pytest.mark.parametrize("read_by_ai", [True, False])
async def test_too_long_alone_tells_the_limit_and_asks_the_minutes(text, read_by_ai):
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, AT, text, _three_hours() if read_by_ai else {**ONLY_MINUTES, "duration_minutes": None})
        state = await _state(sessions, uid)
        rows = _future(await _reservations(sessions, patient_id))

    assert LIMIT in _text(sent) and ASKS_MINUTES in _text(sent), _text(sent)
    assert not _long_minutes_left(state["draft"]) and rows == []


@pytest.mark.asyncio
async def test_a_first_visitor_is_told_the_longest_the_clinic_takes():
    """初回の人（メニューが決まっていない）：院のメニューのうち一番長い分数を上限として伝える。60分で黙って進めない。"""
    async with clinic() as (sessions, ids):
        from tests.test_line_change_buttons_real_db import _setup

        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        sent, _ = await _say_at(
            sessions, uid, AT, "明日の15時から3時間でお願いします",
            {**_tomorrow("15:00", menu_name=None, practitioner=None), "duration_minutes": 180},
        )
        rows = await _reservations(sessions, patient_id)

    assert LIMIT in _text(sent) and ASKS_MINUTES in _text(sent), _text(sent)
    assert "ホームページ" not in _text(sent) and rows == []


@pytest.mark.asyncio
async def test_sleeping_only_three_hours_is_not_an_over_limit_request():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _start(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, AT, "昨日3時間しか寝てなくて疲れたので、明日の15時にお願いします", _tomorrow("15:00", duration_minutes=None),
        )

    assert LIMIT not in _text(sent) and "15:00" in _text(sent), _text(sent)


# ─── 手続きの途中：上限を伝えて、いまの質問・確認・候補をそのまま出し直す ───


async def _reach(where: str, sessions, ids, uid, patient_id, menus):
    """それぞれの場面まで進める。返すのは最後に送られた返事。"""
    if where == "ask_datetime":
        sent, _ = await _say_at(sessions, uid, AT, "60分で予約したいです", _new(None, date=None))
    elif where == "ask_minutes":
        async with sessions() as db:  # 前回の記録の無い分数を聞く場面（相談の人・メニューだけ言った人）
            menu = await db.get(Menu, menus["extension"])
            name = menu.name
        sent, _ = await _say_at(sessions, uid, AT, f"{name}で予約したいです", {**ONLY_MINUTES, "menu_name": name, "menu_hint": name})
    elif where == "usual":
        await _usual(sessions, patient_id, menus, practitioner_id=ids["tokita"])
        sent, _ = await _say_at(sessions, uid, AT, "明日の15時でお願いします", _tomorrow("15:00", menu_name=None, practitioner=None, duration_minutes=None))
    elif where == "booking_confirm":
        sent, _ = await _say_at(sessions, uid, AT, "明日の15時でお願いします", _tomorrow("15:00"))
    elif where in {"candidates", "slot_confirm"}:
        sent, _ = await _say_at(sessions, uid, AT, "明日予約したいです", {**_tomorrow("15:00"), "time": None})
        if where == "slot_confirm":
            label = next(b["label"] for b in _buttons(sent) if (b.get("label") or "")[:1].isdigit() or ":" in (b.get("label") or ""))
            sent, _ = await _press_at(sessions, uid, AT, sent, label)
    else:
        raise AssertionError(where)
    return sent


_NEW_MODES = {
    "ask_datetime": "waiting_datetime",
    "ask_minutes": "waiting_time_duration",
    "usual": "autopilot_confirm_usual",
    "booking_confirm": "autopilot_booking_confirm",
    "candidates": "adjusting",
    "slot_confirm": "autopilot_slot_confirm",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("where", sorted(_NEW_MODES))
async def test_midway_the_limit_is_told_and_the_same_question_is_asked_again(where):
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        before_sent = await _reach(where, sessions, ids, uid, patient_id, menus)
        before = await _state(sessions, uid)
        first, _ = await _say_at(sessions, uid, AT, "3時間でお願いします", _three_hours())
        middle = await _state(sessions, uid)
        second, _ = await _say_at(sessions, uid, AT, "やっぱり2時間半で", _three_hours(duration_minutes=150))
        after = await _state(sessions, uid)
        rows = _future(await _reservations(sessions, patient_id))

    assert before["mode"] == _NEW_MODES[where], before["mode"]
    for state in (middle, after):
        assert state["mode"] == before["mode"], _text(first)
        assert _heard(state) == _heard(before)
    for sent in (first, second):
        assert LIMIT in _text(sent), _text(sent)
        assert before_sent[-1]["text"] in _text(sent), _text(sent)
        assert [b.get("label") for b in _buttons(sent)] == [b.get("label") for b in _buttons(before_sent)]
    # 2回続いたら、電話の案内も添える（Q30）
    assert CALL_US not in _text(first) and CALL_US in _text(second), _text(second)
    assert rows == []


@pytest.mark.asyncio
async def test_the_phone_is_not_added_when_something_else_was_said_in_between():
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _reach("booking_confirm", sessions, ids, uid, patient_id, menus)
        await _say_at(sessions, uid, AT, "3時間でお願いします", _three_hours())
        await _say_at(sessions, uid, AT, "90分でお願いします", {**ONLY_MINUTES, "duration_minutes": 90})
        sent, _ = await _say_at(sessions, uid, AT, "3時間でお願いします", _three_hours())

    assert LIMIT in _text(sent) and CALL_US not in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_yes_after_the_limit_books_the_original_length():
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _reach("booking_confirm", sessions, ids, uid, patient_id, menus)
        sent, _ = await _say_at(sessions, uid, AT, "3時間でお願いします", _three_hours())
        await _press_at(sessions, uid, AT, sent, "はい")
        rows = _future(await _reservations(sessions, patient_id))

    assert [_minutes(r) for r in rows] == [60]


@pytest.mark.asyncio
async def test_a_new_time_in_the_same_sentence_is_taken_and_the_length_stays():
    """確認の途中の「やっぱり16時から3時間で」：時刻は受けて、分数は元のまま。上限を伝える。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _reach("booking_confirm", sessions, ids, uid, patient_id, menus)
        sent, _ = await _say_at(sessions, uid, AT, "やっぱり16時から3時間で", _three_hours(time="16:00"))
        state = await _state(sessions, uid)

    assert LIMIT in _text(sent) and "16:00" in _text(sent) and "17:00" in _text(sent), _text(sent)
    assert not _long_minutes_left(state["draft"]), state["draft"]


@pytest.mark.asyncio
async def test_twice_as_long_over_the_limit_is_treated_the_same():
    """90分の確認の途中の「倍で」＝180分（A17）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _say_at(sessions, uid, AT, "明日の15時から90分でお願いします", _tomorrow("15:00", duration_minutes=90))
        sent, _ = await _say_at(sessions, uid, AT, "倍でお願いします", {**ONLY_MINUTES, "duration_minutes": None})
        state = await _state(sessions, uid)

    assert LIMIT in _text(sent) and "15:00" in _text(sent) and "16:30" in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_booking_confirm"


@pytest.mark.asyncio
async def test_insurance_is_told_the_limit_of_the_longer_insurance_menu():
    """保険診療（15分固定）は、長く言われたら保険延長に替わる（C17）。上限も保険延長のもの。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _say_at(
            sessions, uid, AT, "明日の15時に保険診療でお願いします",
            _tomorrow("15:00", menu_name="保険診療", menu_hint="保険診療", duration_minutes=None),
        )
        sent, _ = await _say_at(sessions, uid, AT, "3時間でお願いします", _three_hours())
        ok, _ = await _say_at(sessions, uid, AT, "40分でお願いします", {**ONLY_MINUTES, "duration_minutes": 40})

    assert "保険延長" in _text(sent) and LIMIT in _text(sent), _text(sent)
    assert "15:40" in _text(ok), _text(ok)


@pytest.mark.asyncio
async def test_a_menu_with_a_set_length_says_so_and_goes_on():
    """施術時間が決まっているメニュー：言い直しは頼まず、その分数での案内だと伝えて進める（CD44）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        async with sessions() as db:
            db.add(Menu(name="産後ケア", duration_minutes=50, is_active=True, display_order=5, color_id=menus["self_pay_color"]))
            await db.commit()
        sent, _ = await _say_at(
            sessions, uid, AT, "明日の15時に産後ケアを3時間でお願いします",
            _tomorrow("15:00", menu_name="産後ケア", menu_hint="産後ケア", duration_minutes=180),
        )

    assert "50分でのご案内" in _text(sent) and "15:50" in _text(sent), _text(sent)


# ─── 今ある予約の変更・取消の途中 ───


async def _one_reservation(sessions, ids, minutes=60):
    uid, patient_id = await _patient(sessions)
    from tests.test_line_change_buttons_real_db import _setup

    menus = await _setup(sessions)
    own = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "15:00", minutes, menus["muscle"], menus["self_pay_color"])
    return uid, patient_id, menus, own


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        ("施術時間を3時間に変更したいです", {"intent": "change", "duration_minutes": 180}),
        ("3時間にしてほしいです", {"intent": "new", "duration_minutes": 180}),
        ("予約の施術時間を180分にしてもらえますか", {"intent": "change", "duration_minutes": 180}),
        ("施術時間を倍にしてください", {"intent": "change", "duration_minutes": None}),
    ],
)
async def test_lengthening_a_reservation_over_the_limit_asks_again_and_does_not_move_it(text, parse):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus, own = await _one_reservation(sessions, ids, minutes=90)
        sent, _ = await _say_at(sessions, uid, AT, text, {"date": None, "time": None, **parse})
        state = await _state(sessions, uid)
        unchanged = await _get(sessions, own)
        ok, _ = await _say_at(sessions, uid, AT, "じゃあ120分で", {**ONLY_MINUTES, "duration_minutes": 120})
        done, _ = await _press_at(sessions, uid, AT, ok, "はい")
        moved = await _get(sessions, own)

    assert LIMIT in _text(sent) and ASKS_MINUTES in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_change_datetime"
    assert _minutes(unchanged) == 90
    assert _minutes(moved) == 120, _text(ok) + _text(done)


@pytest.mark.asyncio
async def test_twice_as_long_within_the_limit_is_a_change_of_the_length():
    """「施術時間を倍に」：今の予約の60分の倍＝120分をコードが計算して、変更の確認（A17）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus, own = await _one_reservation(sessions, ids)
        sent, _ = await _say_at(sessions, uid, AT, "施術時間を倍にしてください", {"intent": "change", "date": None, "time": None})
        await _press_at(sessions, uid, AT, sent, "はい")
        moved = await _get(sessions, own)

    assert "15:00" in _text(sent) and "17:00" in _text(sent), _text(sent)
    assert _minutes(moved) == 120


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["what", "duration", "confirm"])
async def test_in_the_middle_of_a_change_the_same_question_is_asked_again(where):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus, own = await _one_reservation(sessions, ids)
        before_sent, _ = await _say_at(sessions, uid, AT, "予約を変更したいです", {"intent": "change", "date": None, "time": None})
        if where == "duration":
            before_sent, _ = await _press_at(sessions, uid, AT, before_sent, "施術時間を変更したい")
        elif where == "confirm":
            before_sent, _ = await _say_at(sessions, uid, AT, "16時でお願いします", {**ONLY_MINUTES, "time": "16:00", "duration_minutes": None})
        before = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, AT, "3時間でお願いします", _three_hours())
        after = await _state(sessions, uid)
        unchanged = await _get(sessions, own)

    assert LIMIT in _text(sent) and before_sent[-1]["text"] in _text(sent), _text(sent)
    assert after["mode"] == before["mode"] and _heard(after) == _heard(before)
    assert _minutes(unchanged) == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("parse", [_three_hours(), {**_three_hours(), "intent": "change"}])
async def test_while_confirming_a_cancel_it_becomes_a_change_of_that_reservation(parse):
    """取消の確認の途中の「3時間お願いします」：取り消さず、その予約の施術時間の言い直しを頼む（A16 の P23）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus, own = await _one_reservation(sessions, ids)
        await _say_at(sessions, uid, AT, "キャンセルしたいです", {"intent": "cancel"})
        sent, _ = await _say_at(sessions, uid, AT, "やっぱり3時間でお願いします", parse)
        state = await _state(sessions, uid)
        kept = await _get(sessions, own)

    assert "キャンセルはいたしません" in _text(sent) and LIMIT in _text(sent) and ASKS_MINUTES in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_change_datetime" and state["draft"]["autopilot_change_reservation_id"] == own
    assert kept.status == "CONFIRMED" and _minutes(kept) == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_first", [True, False])
async def test_with_two_reservations_the_list_is_shown_with_the_limit(cancel_first):
    async with clinic() as (sessions, ids):
        uid, patient_id, menus, own = await _one_reservation(sessions, ids)
        await _reserve(sessions, patient_id, ids["tokita"], TOMORROW + timedelta(days=1), "11:00", 60, menus["muscle"], menus["self_pay_color"])
        if cancel_first:
            await _say_at(sessions, uid, AT, "キャンセルしたいです", {"intent": "cancel"})
        sent, _ = await _say_at(sessions, uid, AT, "施術時間を3時間に変更したいです", {"intent": "change", "duration_minutes": 180, "date": None, "time": None})
        state = await _state(sessions, uid)
        again, _ = await _say_at(sessions, uid, AT, "3時間でお願いします", _three_hours())
        kept = await _get(sessions, own)

    assert LIMIT in _text(sent) and len(_buttons(sent)) >= 2, _text(sent)
    assert state["mode"] == "autopilot_change_select"
    assert LIMIT in _text(again) and CALL_US in _text(again) and len(_buttons(again)) >= 2, _text(again)
    assert kept.status == "CONFIRMED"


@pytest.mark.asyncio
async def test_a_new_time_with_too_many_minutes_moves_only_the_time():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus, own = await _one_reservation(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, AT, "明日の予約を16時から3時間に変更したいです",
            {"intent": "change", "duration_minutes": 180, "date": TOMORROW.isoformat(), "time": "16:00", "current_date": TOMORROW.isoformat()},
        )
        await _press_at(sessions, uid, AT, sent, "はい")
        moved = await _get(sessions, own)

    assert LIMIT in _text(sent) and "16:00" in _text(sent), _text(sent)
    assert moved.start_time.astimezone(JST).strftime("%H:%M") == "16:00" and _minutes(moved) == 60


@pytest.mark.asyncio
async def test_without_a_reservation_a_change_request_still_ends_with_not_found():
    """予約が無い人の「3時間に変更したい」は、上限の話にせず今までどおり（Q09）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        sent, _ = await _say_at(sessions, uid, AT, "施術時間を3時間に変更したいです", {"intent": "change", "duration_minutes": 180})

    assert "見つかりませんでした" in _text(sent), _text(sent)
