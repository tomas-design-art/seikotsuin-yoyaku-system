"""LINE自動予約：変更の途中で言い足されたとき、先に頼まれた内容（担当・分数・メニュー・日）を忘れない。本物の PostgreSQL で固定する。

直す前の穴（2026-12-23 の点検）：
  - 上田への変更が断られたあとの「17時は？」を、今の担当（時田）で探していた
  - 「保険延長30分」の候補のあとの「18時で」が、今の予約の60分・元のメニューに戻っていた
  - 担当を替えて候補を出したあとの日付だけで、今の担当の枠が先頭に出ていた
  - 動かし先の日に枠が無いのに、そのことを伝えずに日時を聞き直していた（日だけで言われたとき）
  - 休診日と伝えたすぐあとの「17時は？」を、今の予約の日・今日の17時として進めていた
  - 今の担当を名指しした変更で、別の担当の枠を黙って混ぜていた

決めごと：
  - 原則1・D8・F2：その1通で言い直されたところだけ差し替える。言われなかったところは、変更の下書きの値のまま
  - CD57・Q18：「どなたでも」「担当は今のままで」は、頼んだ担当を外して今の担当に戻す
  - F13・CD54：取れなかった変更先のあとの分数は、その変更先が起点
  - E4・CD13・CD82：日付を言わない返事で、話していた日を動かさない。休診日のあとの時刻は覚えて、日にちを聞く
  - D14・F12・CD48：空いていないのは何時が・誰がかを伝える。名指しされたら、ほかの担当の枠を出さない
  - D9・D13：確認に書いた内容と、「はい」のあとの予約が同じ
"""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.date_override import DateOverride
from app.models.reservation import Reservation
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _reserve
from tests.test_line_change_cancel_real_db import _at, _buttons, _day, _reservation, _set_state, _state, clinic, tap
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_r5_confirm_real_db import _label, _ready
from tests.test_line_r5_misc_real_db import _NEVER_SAID, _candidates, _labels, _notifications, _stop_all_day
from tests.test_line_shorten_real_db import _stop

_YES = "action=confirm&form=change&answer=yes"


def _asked_day():
    """変更先として頼む日（今の予約は _day() の 13:00）。"""
    return _day(12)


def _other_day():
    """途中で言い直す日。"""
    return _day(19)


def _md(day) -> str:
    return f"{day.month}/{day.day}"


def _parse(day=None, start=None, **extra) -> dict:
    parse = {"intent": "change", "has_reservation_intent": True, **extra}
    if day:
        parse["date"] = day.isoformat()
    if start:
        parse["time"] = start
    return parse


async def _close(sessions, day) -> None:
    async with sessions() as db:
        db.add(DateOverride(date=day, is_open=False, label="臨時休診"))
        await db.commit()


async def _begin(sessions, ids):
    """_day() 13:00〜14:00（時田・マッスルセラピー60分）の予約があり、変更の日時を聞いているところ。"""
    uid, patient_id, menus = await _ready(sessions, ids)
    own = await _reserve(
        sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"]
    )
    await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
    return uid, own, menus


async def _ask_ueda_30(sessions, uid) -> list[dict]:
    """頼んだ内容：_asked_day() の16時・上田・保険延長30分。"""
    sent, _ = await say(
        sessions, uid, f"{_md(_asked_day())}の16時に上田先生の保険延長30分に変更してください",
        _parse(_asked_day(), "16:00", practitioner="上田", duration_minutes=30, menu_name="保険延長", menu_hint="保険延長"),
    )
    return sent


async def _reach(sessions, ids, state: str):
    """頼んだ内容のまま、4つの状態のどれかまで進める。"""
    uid, own, menus = await _begin(sessions, ids)
    day = _asked_day()
    if state == "offered":  # 候補を出した（16:00 の上田は止め。近くの上田の枠が候補）
        await _stop(sessions, ids["ueda"], day, "15:30", "16:30", "枠オサエ")
        sent = await _ask_ueda_30(sessions, uid)
        candidates = _candidates(await _state(sessions, uid))
        assert candidates and {c["practitioner_id"] for c in candidates} == {ids["ueda"]}, _text(sent)
    elif state == "closed":  # 日時待ち（頼んだ日が休診日だった）
        await _close(sessions, day)
        sent = await _ask_ueda_30(sessions, uid)
        assert "休診" in _text(sent), _text(sent)
    elif state == "confirm":  # 最終確認
        sent = await _ask_ueda_30(sessions, uid)
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
    else:  # 断ったあと（「はい」の時点で上田のその日が全部止まっていた。候補なし）
        await _ask_ueda_30(sessions, uid)
        await _stop(sessions, ids["ueda"], day, "09:00", "21:00", "休暇")
        sent = await tap(sessions, uid, _YES)
        assert "上田" in _text(sent) and "ございません" in _text(sent), _text(sent)
        assert not _candidates(await _state(sessions, uid))
    return uid, own, menus, sent


def _menu_id(menus: dict, name: str) -> int:
    return menus[{"保険延長": "extension", "マッスルセラピー": "muscle", "保険診療": "insurance"}[name]]


async def _finish_and_compare(sessions, uid, own, menus, ids, sent, *, day, start, minutes, who, menu) -> None:
    """（候補なら先頭を押し）確認の文の内容と、「はい」のあとの予約が同じで、頼まれた内容になっている（D8・D9・D13）。

    start が None なら、時刻は候補の先頭のもの。
    """
    before = await _reservation(sessions, own)
    assert before.start_time.astimezone(JST) == _at(_day(), "13:00"), "確認の前に予約が動いた"
    if [b.get("label") for b in _buttons(sent)] != ["はい", "いいえ"]:
        candidates = _candidates(await _state(sessions, uid))
        assert candidates, f"確認でも候補でもない: {_text(sent)}"
        assert {c["practitioner_id"] for c in candidates} == {ids[who]}, f"頼まれた担当でない枠: {candidates}"
        assert {c["date"] for c in candidates} == {day.isoformat()}, candidates
        start = start or candidates[0]["start"]
        sent, _ = await press(sessions, uid, sent, _labels(sent)[0])
    text = _text(sent)
    assert [b.get("label") for b in _buttons(sent)] == ["はい", "いいえ"], text
    if start is None:  # 候補を挟まずに確認が出た。時刻は、確認に出しているもの
        shown = (await _state(sessions, uid))["draft"]["autopilot_change_start_time_iso"]
        start = datetime.fromisoformat(shown).astimezone(JST).strftime("%H:%M")
    begin = _at(day, start)
    name = {"tokita": "時田", "ueda": "上田"}[who]
    for piece in (_label(day), start, (begin + timedelta(minutes=minutes)).strftime("%H:%M"), name, menu):
        assert piece in text, f"「{piece}」が無い: {text}"
    done, _ = await press(sessions, uid, sent, "はい")
    moved = await _reservation(sessions, own)
    assert (
        moved.start_time.astimezone(JST),
        moved.end_time.astimezone(JST),
        moved.practitioner_id,
        moved.menu_id,
    ) == (begin, begin + timedelta(minutes=minutes), ids[who], _menu_id(menus, menu)), _text(done)
    state = await _state(sessions, uid)
    assert state["mode"] == "idle"
    assert not [key for key in state["draft"] if key.startswith("autopilot_change")], f"終わった変更が残る: {state['draft']}"


# ─── (1) 状態 × 言い足し：言われたところだけ差し替え、ほかは頼まれたまま ───

# 言葉・読み取り → 変わるところ（day・start・minutes・who・menu）。start=None は候補から選ぶ
_ADDED = {
    "time": ("18時でお願いします", lambda: _parse(None, "18:00"), {"start": "18:00"}),
    "time_question": (
        "18時は？",
        lambda: _parse(None, "18:00", intent="question", question_category="availability"),
        {"start": "18:00"},
    ),
    "day_and_time": (
        lambda: f"{_md(_other_day())}の18時でお願いします",
        lambda: _parse(_other_day(), "18:00"),
        {"day": "other", "start": "18:00"},
    ),
    "day": (
        lambda: f"やっぱり{_md(_other_day())}でお願いします",
        lambda: _parse(_other_day()),
        {"day": "other", "start": None},
    ),
    "minutes": ("40分でお願いします", lambda: _parse(duration_minutes=40), {"minutes": 40, "start": None}),
    "practitioner": ("時田先生でお願いします", lambda: _parse(practitioner="時田"), {"who": "tokita"}),
    "menu": (
        "マッスルセラピーでお願いします",
        lambda: _parse(menu_name="マッスルセラピー", menu_hint="マッスルセラピー"),
        {"menu": "マッスルセラピー", "start": None},
    ),
    "release": ("担当はどなたでも大丈夫です", lambda: _parse(), {"who": "tokita"}),
    "release_current": ("担当は今のままでお願いします", lambda: _parse(), {"who": "tokita"}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("state,added", [
    *[("offered", added) for added in _ADDED],
    ("closed", "day_and_time"),
    ("closed", "day"),
    *[("confirm", added) for added in _ADDED],
    ("refused", "day_and_time"),
    ("refused", "day"),
    ("refused", "practitioner"),
])
async def test_only_what_was_reworded_changes_and_the_rest_is_kept(state, added):
    """頼んだ「16時・上田・保険延長30分」に1つ言い足す → 言われたところだけ変わり、確認の文と「はい」のあとの予約が同じ（原則1・D8）。"""
    words, parse, changed = _ADDED[added]
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _reach(sessions, ids, state)
        sent, _ = await say(sessions, uid, words() if callable(words) else words, parse())
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_other_day() if changed.get("day") == "other" else _asked_day(),
            start=changed.get("start", "16:00"),
            minutes=changed.get("minutes", 30),
            who=changed.get("who", "ueda"),
            menu=changed.get("menu", "保険延長"),
        )


@pytest.mark.asyncio
async def test_a_time_after_the_refusal_is_searched_for_the_requested_practitioner():
    """「1/4 16:00〜は上田の空きがございません」→「17時は？」：時田ではなく、上田の1/4 17時を探す（F2・E4・CD88）。"""
    async with clinic() as (sessions, ids):
        uid, own, _menus, _ = await _reach(sessions, ids, "refused")
        sent, _ = await say(sessions, uid, "17時は？", _parse(None, "17:00"))
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    text = _text(sent)
    for piece in (_label(_asked_day()), "17:00", "上田", "ございません"):
        assert piece in text, f"「{piece}」が無い: {text}"
    assert state["mode"] == "autopilot_change_datetime" and not _candidates(state)
    assert untouched.practitioner_id == ids["tokita"]


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["担当はどなたでも大丈夫です", "担当は今のままでお願いします"])
async def test_taking_back_the_practitioner_after_the_refusal_goes_back_to_the_current_one(words):
    """断ったあとの「どなたでも」：担当は今のままと伝えて日時を聞き直す（P31 の A71・CD57）。続く「16時で」は時田・30分・保険延長。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _reach(sessions, ids, "refused")
        asked, _ = await say(sessions, uid, words, _parse())
        sent, _ = await say(sessions, uid, "16時でお願いします", _parse(None, "16:00"))
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_asked_day(), start="16:00", minutes=30, who="tokita", menu="保険延長",
        )

    assert "担当は今のまま" in _text(asked) and "日時" in _text(asked), _text(asked)


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse,who,menu", [
    ("保険延長でお願いします", lambda: _parse(menu_name="保険延長", menu_hint="保険延長"), "tokita", "保険延長"),
    ("上田先生でお願いします", lambda: _parse(practitioner="上田"), "ueda", "マッスルセラピー"),
])
async def test_a_menu_or_a_practitioner_after_the_refusal_changes_only_that_part(words, parse, who, menu):
    """断ったあとの担当・メニューだけの返事：今の予約のそこだけを変える。取れなかった変更先の分数・担当は混ぜない（P31 の A20・A22）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _reach(sessions, ids, "refused")
        sent, _ = await say(sessions, uid, words, parse())
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=_day(), start="13:00", minutes=60, who=who, menu=menu,
        )


@pytest.mark.asyncio
async def test_the_current_menu_after_the_refusal_only_replaces_the_requested_menu():
    """断ったあとに今の予約のメニューを言われた：変わるところが無いので確認は出さず、どこを変えるかを聞く。次の日時は、上田・30分のまま。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _reach(sessions, ids, "refused")
        asked, _ = await say(
            sessions, uid, "マッスルセラピーでお願いします", _parse(menu_name="マッスルセラピー", menu_hint="マッスルセラピー")
        )
        sent, _ = await say(
            sessions, uid, f"{_md(_other_day())}の16時でお願いします", _parse(_other_day(), "16:00")
        )
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_other_day(), start="16:00", minutes=30, who="ueda", menu="マッスルセラピー",
        )

    assert "どのようにご変更されますか" in _text(asked), _text(asked)


@pytest.mark.asyncio
async def test_a_shorter_length_after_the_refusal_starts_from_the_refused_slot():
    """上田・16:00・保険延長60分が断られ、20分だけ空いている：「20分でも」は、その変更先の上田・20分・保険延長（F13・CD54）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus = await _begin(sessions, ids)
        day = _asked_day()
        await _stop(sessions, ids["ueda"], day, "09:00", "16:00", "枠オサエ")
        await _stop(sessions, ids["ueda"], day, "16:20", "21:00", "枠オサエ")
        refused, _ = await say(
            sessions, uid, f"{_md(day)}の16時に上田先生の保険延長60分に変更してください",
            _parse(day, "16:00", practitioner="上田", duration_minutes=60, menu_name="保険延長", menu_hint="保険延長"),
        )
        sent, _ = await say(sessions, uid, "20分でもだめですか？", _parse(duration_minutes=20))
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=day, start="16:00", minutes=20, who="ueda", menu="保険延長",
        )

    assert "上田" in _text(refused) and "ございません" in _text(refused), _text(refused)


@pytest.mark.asyncio
async def test_the_fitted_length_is_not_carried_to_another_day():
    """その日に収めるために「20分でも」と縮めたあと「やっぱり1/11の16時で」：縮めた分数は持ち越さない。担当は残す（CD49）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus = await _begin(sessions, ids)
        day = _asked_day()
        await _stop(sessions, ids["ueda"], day, "09:00", "16:00", "枠オサエ")
        await _stop(sessions, ids["ueda"], day, "16:45", "21:00", "枠オサエ")
        await say(
            sessions, uid, f"{_md(day)}の16時に上田先生に変更してください", _parse(day, "16:00", practitioner="上田")
        )
        fitted, _ = await say(sessions, uid, "20分でもだめですか？", _parse(duration_minutes=20))
        assert "20分" in _text(fitted) or "16:00〜16:20" in _text(fitted), _text(fitted)
        sent, _ = await say(
            sessions, uid, f"やっぱり{_md(_other_day())}の16時でお願いします", _parse(_other_day(), "16:00")
        )
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_other_day(), start="16:00", minutes=60, who="ueda", menu="マッスルセラピー",
        )


@pytest.mark.asyncio
async def test_an_afternoon_wish_keeps_the_requested_contents():
    """候補を出したあとの「夕方で」も、上田・30分・保険延長のまま（P30 の A11・原則1）。日は変更する予約の日（同）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _reach(sessions, ids, "offered")
        sent, _ = await say(sessions, uid, "夕方でお願いします", _parse(None, "17:00"))
        candidates = _candidates(await _state(sessions, uid))
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=_day(), start=None, minutes=30, who="ueda", menu="保険延長",
        )

    assert all(c["start"] >= "16:00" for c in candidates), candidates


@pytest.mark.asyncio
async def test_no_after_the_confirmation_forgets_the_requested_contents():
    """最終確認に「いいえ」だけ：頼んだ内容は捨てる（P34 の A02）。次に日時だけ言われたら、今の予約の担当・分数・メニューのまま。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, confirm = await _reach(sessions, ids, "confirm")
        await press(sessions, uid, confirm, "いいえ")
        sent, _ = await say(
            sessions, uid, f"{_md(_other_day())}の15時でお願いします", _parse(_other_day(), "15:00")
        )
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_other_day(), start="15:00", minutes=60, who="tokita", menu="マッスルセラピー",
        )


@pytest.mark.asyncio
async def test_a_change_of_another_reservation_does_not_inherit_the_contents():
    """断られたあと、別の予約の変更に移った：前の変更の担当・分数・メニューを引き継がない（受け持ち1）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _reach(sessions, ids, "refused")
        async with sessions() as db:
            patient_id = (await db.get(Reservation, own)).patient_id
        second = await _reserve(
            sessions, patient_id, ids["tokita"], _day(8), "10:00", 45, menus["muscle"], menus["self_pay_color"]
        )
        # 変更の話を始め直して、もう1つの予約を選ぶ
        listed, _ = await say(sessions, uid, "別の予約を変更したいです", _parse())
        picked = await tap(sessions, uid, f"action=change_select&reservation_id={second}")
        sent, _ = await say(
            sessions, uid, f"{_md(_other_day())}の15時でお願いします", _parse(_other_day(), "15:00")
        )
        state = await _state(sessions, uid)

    draft = state["draft"]
    assert state["mode"] == "autopilot_change_confirm", (_text(listed), _text(picked), _text(sent))
    assert draft["autopilot_change_reservation_id"] == second
    assert draft["autopilot_change_practitioner_id"] == ids["tokita"], _text(sent)
    assert draft["autopilot_change_start_time_iso"] == _at(_other_day(), "15:00").isoformat()
    assert draft["autopilot_change_end_time_iso"] == _at(_other_day(), "15:45").isoformat()
    assert "マッスルセラピー" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("item", ["autopilot_change_datetime", "autopilot_change_what"])
async def test_the_contents_said_with_the_first_request_are_kept(item):
    """変更の入口で日だけ言われたとき（「1/4に上田先生の30分に変更したい」）も、そのあとの時刻だけで上田・30分のまま。"""
    async with clinic() as (sessions, ids):
        uid, own, menus = await _begin(sessions, ids)
        if item == "autopilot_change_what":
            await _set_state(sessions, uid, "idle", {})
        await say(
            sessions, uid, f"予約を{_md(_asked_day())}に上田先生の30分に変更したいです",
            _parse(_asked_day(), practitioner="上田", duration_minutes=30),
        )
        sent, _ = await say(sessions, uid, "19時10分でお願いします", _parse(None, "19:10"))
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_asked_day(), start="19:10", minutes=30, who="ueda", menu="マッスルセラピー",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse,earliest", [
    ("もう少し遅い時間がいいです", lambda: _parse(constraints=["later"]), "16:15"),
    ("17時以降でお願いします", lambda: _parse(constraints=["after:17:00"]), "17:00"),
])
async def test_a_range_wish_during_the_confirmation_keeps_the_requested_contents(words, parse, earliest):
    """確認の途中の「もう少し遅く」「17時以降で」：出し直す候補も、頼まれた上田・30分・保険延長（原則1・P34×A12）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _reach(sessions, ids, "confirm")
        sent, _ = await say(sessions, uid, words, parse())
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_asked_day(), start=None, minutes=30, who="ueda", menu="保険延長",
        )
        moved = await _reservation(sessions, own)

    assert moved.start_time.astimezone(JST) >= _at(_asked_day(), earliest)


@pytest.mark.asyncio
@pytest.mark.parametrize("item,keeps", [("datetime", True), ("duration", False), ("menu", False), ("practitioner", False)])
async def test_only_the_datetime_button_keeps_the_requested_contents(item, keeps):
    """断ったあとの4つのボタン：［日時を変更したい］は頼まれた内容のまま日時を聞く（原則1）。ほかは今の予約のその項目の話（F6・F7）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _reach(sessions, ids, "refused")
        await tap(sessions, uid, f"action=change_item&item={item}")
        draft = (await _state(sessions, uid))["draft"]
        sent, _ = await say(sessions, uid, f"{_md(_other_day())}の16時でお願いします", _parse(_other_day(), "16:00"))
        expected = (
            {"minutes": 30, "who": "ueda", "menu": "保険延長"} if keeps
            else {"minutes": 60, "who": "tokita", "menu": "マッスルセラピー"}
        )
        await _finish_and_compare(sessions, uid, own, menus, ids, sent, day=_other_day(), start="16:00", **expected)

    assert bool(draft.get("autopilot_change_said")) is keeps, draft


@pytest.mark.asyncio
async def test_the_contents_said_before_the_list_are_kept_after_the_pick():
    """予約が2件ある人の「保険延長30分に変更したい」→ 一覧 →「2番で」→ 日時：選んだ予約が、保険延長・30分になる（原則1）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        first = await _reserve(
            sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"]
        )
        own = await _reserve(
            sessions, patient_id, ids["tokita"], _day(8), "11:00", 60, menus["muscle"], menus["self_pay_color"]
        )
        await say(
            sessions, uid, "予約を保険延長30分に変更したいです",
            _parse(duration_minutes=30, menu_name="保険延長", menu_hint="保険延長"),
        )
        listed = await _state(sessions, uid)
        await say(sessions, uid, "2番でお願いします", _parse())
        sent, _ = await say(sessions, uid, f"{_md(_asked_day())}の16時でお願いします", _parse(_asked_day(), "16:00"))
        shown = _text(sent)
        await press(sessions, uid, sent, "はい")
        moved, untouched = await _reservation(sessions, own), await _reservation(sessions, first)

    assert listed["mode"] == "autopilot_change_select", listed
    assert "保険延長" in shown and "16:30" in shown, shown
    assert moved.start_time.astimezone(JST) == _at(_asked_day(), "16:00")
    assert (moved.end_time - moved.start_time) == timedelta(minutes=30) and moved.menu_id == menus["extension"]
    assert untouched.start_time.astimezone(JST) == _at(_day(), "13:00") and untouched.menu_id == menus["muscle"]


# ─── (2) 日だけで頼まれた変更先に、出せる枠が1つも無い ───


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["waiting", "idle"])
@pytest.mark.parametrize("named", [None, "上田"])
async def test_a_day_without_any_slot_is_said_to_have_none(entry, named):
    """「1/4でお願いします」：その日に枠が無ければ、日と（名指しなら担当と）空きが無いことを伝えてから日時を聞く（D14・F12・D9）。"""
    async with clinic() as (sessions, ids):
        uid, own, _menus = await _begin(sessions, ids)
        if entry == "idle":
            await _set_state(sessions, uid, "idle", {})
        if named:
            await _stop(sessions, ids["ueda"], _asked_day(), "09:00", "21:00", "休暇")
        else:
            await _stop_all_day(sessions, ids, _asked_day())
        extra = {"practitioner": named} if named else {}
        sent, _ = await say(
            sessions, uid, f"予約を{_md(_asked_day())}{'の上田先生' if named else ''}に変更したいです",
            _parse(_asked_day(), **extra),
        )
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    text = _text(sent)
    for piece in (_label(_asked_day()), "ございません", "日時", *([named] if named else [])):
        assert piece in text, f"「{piece}」が無い: {text}"
    for word in _NEVER_SAID:
        assert word not in text, f"「{word}」と書いている: {text}"
    assert state["mode"] == "autopilot_change_datetime" and not _candidates(state)
    assert untouched.start_time.astimezone(JST) == _at(_day(), "13:00")


@pytest.mark.asyncio
async def test_a_time_after_a_day_without_slots_stays_on_that_day():
    """枠の無い日を伝えたすぐあとの時刻だけ：話していた日のその時刻のこと（E4）。今の予約の日へ移さない。"""
    async with clinic() as (sessions, ids):
        uid, _own, _menus = await _begin(sessions, ids)
        await _stop_all_day(sessions, ids, _asked_day())
        await say(sessions, uid, f"{_md(_asked_day())}に変更したいです", _parse(_asked_day()))
        sent, _ = await say(sessions, uid, "17時は？", _parse(None, "17:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _label(_asked_day()) in text and "17:00" in text and "空きがございません" in text, text
    assert state["mode"] == "autopilot_change_datetime"


# ─── (3) 休診日と伝えたすぐあとの時刻だけ：時刻を覚えて、日にちを聞く（CD82・E4） ───


@pytest.mark.asyncio
async def test_a_time_right_after_a_closed_day_is_remembered_and_the_day_is_asked():
    async with clinic() as (sessions, ids):
        uid, own, menus = await _begin(sessions, ids)
        await _close(sessions, _asked_day())
        closed, _ = await say(
            sessions, uid, f"{_md(_asked_day())}の16時に上田先生に変更してください",
            _parse(_asked_day(), "16:00", practitioner="上田"),
        )
        asked, _ = await say(sessions, uid, "17時は？", _parse(None, "17:00"))
        waiting = await _state(sessions, uid)
        sent, _ = await say(sessions, uid, f"{_md(_other_day())}でお願いします", _parse(_other_day()))
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_other_day(), start="17:00", minutes=60, who="ueda", menu="マッスルセラピー",
        )

    assert "休診" in _text(closed), _text(closed)
    assert "17:00" in _text(asked) and "何日" in _text(asked), _text(asked)
    assert _label(_day()) not in _text(asked), "今の予約の日へ移している"
    assert waiting["mode"] == "autopilot_change_datetime"


@pytest.mark.asyncio
async def test_the_remembered_time_is_only_for_the_answer_right_after_the_closed_day():
    """休診日の案内のあと、日時をそろえて言われたら、そのとおり進む。前の時刻は使わない。"""
    async with clinic() as (sessions, ids):
        uid, own, menus = await _begin(sessions, ids)
        await _close(sessions, _asked_day())
        await say(sessions, uid, f"{_md(_asked_day())}の16時に変更してください", _parse(_asked_day(), "16:00"))
        await say(sessions, uid, "17時は？", _parse(None, "17:00"))
        sent, _ = await say(
            sessions, uid, f"{_md(_other_day())}の10時でお願いします", _parse(_other_day(), "10:00")
        )
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_other_day(), start="10:00", minutes=60, who="tokita", menu="マッスルセラピー",
        )


@pytest.mark.asyncio
async def test_a_time_right_after_a_closed_day_in_a_new_booking_asks_the_day():
    """新しい予約の途中でも同じ（CD82）。今日へ黙って移さない。次の日付で、その時刻の確認になる。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await _close(sessions, _asked_day())
        closed, _ = await say(
            sessions, uid, f"{_md(_asked_day())}にマッスルセラピー60分で予約したいです",
            {"intent": "new", "date": _asked_day().isoformat(), "duration_minutes": 60, "menu_name": "マッスルセラピー"},
        )
        asked, _ = await say(
            sessions, uid, "17時は？",
            {"intent": "question", "time": "17:00", "question_category": "availability"},
        )
        waiting = await _state(sessions, uid)
        sent, _ = await say(
            sessions, uid, f"{_md(_other_day())}でお願いします", {"intent": "new", "date": _other_day().isoformat()}
        )
        assert "休診" in _text(closed), _text(closed)
        assert "17:00" in _text(asked) and "何日" in _text(asked), _text(asked)
        assert not (waiting["draft"].get("autopilot_offer") or {}).get("candidates"), "日を決めずに候補を出している"
        assert _label(_other_day()) in _text(sent) and "17:00" in _text(sent), _text(sent)
        async with sessions() as db:
            before = len((await db.execute(select(Reservation.id))).all())
        await press(sessions, uid, sent, "はい")
        async with sessions() as db:
            rows = (await db.execute(select(Reservation).order_by(Reservation.id))).scalars().all()

    assert len(rows) == before + 1
    assert rows[-1].start_time.astimezone(JST) == _at(_other_day(), "17:00")


# ─── (4) 今の担当を名指しした変更：ほかの担当の枠を黙って混ぜない（CD48・D14・F2） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("stop,offered", [
    (("16:00", "17:00"), True),     # 近くに時田の枠がある
    (("14:00", "21:00"), True),     # 近くに無いが、その日の午前にある
    (("09:00", "21:00"), False),    # その日に1つも無い
])
async def test_naming_the_current_practitioner_offers_only_that_practitioner(stop, offered):
    async with clinic() as (sessions, ids):
        uid, own, _menus = await _begin(sessions, ids)
        day = _asked_day()
        await _stop(sessions, ids["tokita"], day, *stop, "枠オサエ")
        sent, _ = await say(
            sessions, uid, f"{_md(day)}の16時に時田先生で変更してください", _parse(day, "16:00", practitioner="時田")
        )
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    text = _text(sent)
    for piece in (_label(day), "16:00〜", "時田", "空きがございません"):
        assert piece in text, f"「{piece}」が無い: {text}"
    assert "上田" not in text, text
    assert bool(_candidates(state)) is offered, text
    assert all(c["practitioner_id"] == ids["tokita"] for c in _candidates(state)), _candidates(state)
    assert not any("上田" in label for label in _labels(sent)), _labels(sent)
    assert untouched.practitioner_id == ids["tokita"]


@pytest.mark.asyncio
async def test_without_naming_the_other_practitioner_is_offered_after_the_current_one():
    """名指ししていない変更：今の担当が先頭で、何時が・誰が空いていないかを伝えたうえで、ほかの担当の枠も出す（F2・F12・D2）。"""
    async with clinic() as (sessions, ids):
        uid, _own, _menus = await _begin(sessions, ids)
        day = _asked_day()
        await _stop(sessions, ids["tokita"], day, "14:00", "17:00", "枠オサエ")
        sent, _ = await say(sessions, uid, f"{_md(day)}の16時に変更してください", _parse(day, "16:00"))
        candidates = _candidates(await _state(sessions, uid))

    assert "16:00〜は時田" in _text(sent).replace("見本 ", ""), _text(sent)
    assert candidates[0]["practitioner_id"] == ids["tokita"], candidates
    assert ids["ueda"] in {c["practitioner_id"] for c in candidates}, candidates


@pytest.mark.asyncio
async def test_the_named_current_practitioner_is_remembered_on_the_next_message():
    """「時田先生で16時に」→ 候補 →「18時で」：18時の時田が空いていなくても、上田の枠を混ぜない（原則1・CD48）。"""
    async with clinic() as (sessions, ids):
        uid, _own, _menus = await _begin(sessions, ids)
        day = _asked_day()
        await _stop(sessions, ids["tokita"], day, "16:00", "19:00", "枠オサエ")
        await say(
            sessions, uid, f"{_md(day)}の16時に時田先生で変更してください", _parse(day, "16:00", practitioner="時田")
        )
        sent, _ = await say(sessions, uid, "18時でお願いします", _parse(None, "18:00"))
        candidates = _candidates(await _state(sessions, uid))

    assert "18:00〜" in _text(sent) and "時田" in _text(sent), _text(sent)
    assert candidates and {c["practitioner_id"] for c in candidates} == {ids["tokita"]}, candidates


# ─── (5) 候補を番号の言葉で選ぶ（A28） ───


async def _three_offered(sessions, uid) -> list[dict]:
    await say(sessions, uid, f"{_md(_asked_day())}に変更したいです", _parse(_asked_day()))
    candidates = _candidates(await _state(sessions, uid))
    assert len(candidates) == 3, candidates
    return candidates


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["2番でお願いします", "二番で", "2つ目で", "②で", "2でお願いします", "上から2番目"])
async def test_a_spoken_number_picks_that_change_candidate(words):
    async with clinic() as (sessions, ids):
        uid, own, menus = await _begin(sessions, ids)
        candidates = await _three_offered(sessions, uid)
        sent, _ = await say(sessions, uid, words, _parse())
        who = "tokita" if candidates[1]["practitioner_id"] == ids["tokita"] else "ueda"
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_asked_day(), start=candidates[1]["start"], minutes=60, who=who, menu="マッスルセラピー",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["5番でお願いします", "2人で行きます"])
async def test_a_number_that_is_not_a_candidate_picks_nothing(words):
    async with clinic() as (sessions, ids):
        uid, own, _menus = await _begin(sessions, ids)
        await _three_offered(sessions, uid)
        await say(sessions, uid, words, _parse())
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    assert state["mode"] != "autopilot_change_confirm", state
    assert untouched.start_time.astimezone(JST) == _at(_day(), "13:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("state_name", ["closed", "refused"])
async def test_a_number_without_any_candidate_is_not_a_choice(state_name):
    """候補が1つも出ていないときの「2番で」：番号と読まず、日時を聞く（A28 の P26・P31）。"""
    async with clinic() as (sessions, ids):
        uid, own, _menus, _ = await _reach(sessions, ids, state_name)
        assert not _candidates(await _state(sessions, uid))
        sent, _ = await say(sessions, uid, "2番でお願いします", {"intent": "other", "has_reservation_intent": False})
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    assert state["mode"] != "autopilot_change_confirm", _text(sent)
    assert "ご希望日とご希望のお時間を" in _text(sent) and "施術時間を" not in _text(sent), _text(sent)
    assert untouched.start_time.astimezone(JST) == _at(_day(), "13:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("ask,picked_mode,key", [
    ("キャンセルしたい", "autopilot_cancel_confirm", "autopilot_cancel_reservation_id"),
    ("予約を変更したい", "autopilot_change_datetime", "autopilot_change_reservation_id"),
])
@pytest.mark.parametrize("words,picks", [
    ("2番でお願いします", True), ("二番で", True), ("②で", True), ("2つ目で", True), ("2番の予約です", True),
    ("2人で行きます", False), ("3番でお願いします", False),
])
async def test_the_same_number_words_pick_from_the_cancel_and_change_lists(ask, picked_mode, key, words, picks):
    """取消・変更の一覧でも、番号の言葉の読み方は候補と同じ（A28）。"""
    from tests.test_line_booked_replies_real_db import CANCEL, CHANGE, OTHER, _two, send

    async with clinic() as (sessions, ids):
        uid, (first, _d1), (second, _d2) = await _two(sessions, ids)
        await send(sessions, uid, ask, CANCEL if "キャンセル" in ask else CHANGE)
        listed = await _state(sessions, uid)
        await send(sessions, uid, words, OTHER)
        state = await _state(sessions, uid)

    assert listed["mode"].endswith("_select"), listed["mode"]
    if picks:
        assert (state["mode"], int(state["draft"].get(key) or 0)) == (picked_mode, second), state
    else:
        assert state["mode"] == listed["mode"], state


# ─── (6) 確認の途中の言い直し・候補を選んだあとの言い直し ───


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse,day,start", [
    ("{other}の11時で", lambda: _parse(_other_day(), "11:00"), "other", "11:00"),
    ("16時半に変えて", lambda: _parse(None, "16:30"), "asked", "16:30"),
    ("30分早めて", lambda: _parse(), "asked", "15:30"),
    ("1時間後で", lambda: _parse(None, "17:00"), "asked", "17:00"),
    ("30分後にしてください", lambda: _parse(None, "16:30"), "asked", "16:30"),
    ("1時間後でお願いします", lambda: _parse(), "asked", "17:00"),
])
async def test_a_reworded_time_during_the_change_confirmation_is_confirmed_anew(words, parse, day, start):
    """変更の確認（16:00）の途中の言い直し：言われた日時で確認し直す。同じ確認の出し直しにしない（P34・CD92）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _reach(sessions, ids, "confirm")
        sent, _ = await say(sessions, uid, words.format(other=_md(_other_day())), parse())
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent,
            day=_other_day() if day == "other" else _asked_day(), start=start, minutes=30, who="ueda", menu="保険延長",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse,start", [
    ("明後日の11時で", {"intent": "change", "date": "after", "time": "11:00"}, "11:00"),
    ("明後日の11時で", {"intent": "new", "date": "after", "time": "11:00"}, "11:00"),
])
async def test_a_relative_day_during_the_change_confirmation_is_confirmed_anew(words, parse, start):
    """「明後日の11時で」（日付の数字を書かない言い方）でも、言い直した日時の確認になる（P34 の A09）。"""
    from app.utils.datetime_jst import now_jst

    async with clinic() as (sessions, ids):
        uid, _own, _menus, _ = await _reach(sessions, ids, "confirm")
        after = now_jst().date() + timedelta(days=2)
        sent, _ = await say(sessions, uid, words, {**parse, "date": after.isoformat(), "has_reservation_intent": True})
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _label(after) in text and (start in text or "休診" in text or "ございません" in text), text
    if state["mode"] == "autopilot_change_confirm":
        assert state["draft"]["autopilot_change_start_time_iso"] == _at(after, start).isoformat(), text


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse,start", [
    ("30分早めて", {"intent": "change"}, "15:30"),
    ("30分早めてください", {"intent": "new"}, "15:30"),
    ("1時間後で", {"intent": "new", "time": "17:00"}, "17:00"),
    ("30分後に", {"intent": "new", "time": "16:30"}, "16:30"),
])
async def test_a_shift_during_the_usual_confirmation_is_confirmed_anew(words, parse, start):
    """「いつもの内容」の確認（16:00）の途中の「30分早めて」：ずらした時刻で確認し直す（P20 の A19・Q41）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        first, _ = await say(
            sessions, uid, f"{_md(_asked_day())}の16時にいつものでお願いします",
            {"intent": "new", "date": _asked_day().isoformat(), "time": "16:00", "menu_hint": "いつもの"},
        )
        before = await _state(sessions, uid)
        sent, _ = await say(sessions, uid, words, parse)
        state = await _state(sessions, uid)
        shown = _text(sent)
        guard = 0
        while state["mode"] != "idle" and guard < 3:
            sent, _ = await press(sessions, uid, sent, "はい")
            state = await _state(sessions, uid)
            guard += 1
        async with sessions() as db:
            last = (await db.execute(select(Reservation).order_by(Reservation.id.desc()).limit(1))).scalar_one()

    assert before["mode"].startswith("autopilot_"), (before["mode"], _text(first))
    assert start in shown, f"ずらした時刻が無い（{before['mode']}）: {shown}"
    assert last.start_time.astimezone(JST) == _at(_asked_day(), start), shown


@pytest.mark.asyncio
@pytest.mark.parametrize("words,ai_time,start", [("1時間後で", "15:00", "15:00"), ("30分後に", "14:30", "14:30"), ("1時間後で", None, "15:00")])
async def test_a_time_after_the_picked_slot_is_confirmed_anew(words, ai_time, start):
    """新しい予約で候補（14:00）を選んだあとの「1時間後で」：選んだ枠からずらした時刻で確認し直す（P19・Q41）。"""
    from tests.test_line_r5_confirm_restate_real_db import _pick_14

    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await _pick_14(sessions, uid, _asked_day())
        parse = {"intent": "new", **({"time": ai_time} if ai_time else {})}
        sent, _ = await say(sessions, uid, words, parse)
        shown = _text(sent)
        done, _ = await press(sessions, uid, sent, "はい")
        async with sessions() as db:
            last = (await db.execute(select(Reservation).order_by(Reservation.id.desc()).limit(1))).scalar_one()

    assert start in shown and _label(_asked_day()) in shown, shown
    assert last.start_time.astimezone(JST) == _at(_asked_day(), start), _text(done)


# ─── (7) 日時は動いたのに、メニューの切り替えだけ失敗した（D9） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [HTTPException(status_code=500, detail="見本の誤り"), RuntimeError("見本の誤り")])
async def test_a_failed_menu_switch_still_says_the_time_has_moved(error):
    """日時が変わったことと、メニューは医院で確認することを伝える。「最初からやり直してください」とは言わない（D9・I1）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, confirm = await _reach(sessions, ids, "confirm")
        with patch("app.api.line._apply_confirmed_menu_change", AsyncMock(side_effect=error)):
            sent, _ = await press(sessions, uid, confirm, "はい")
        moved = await _reservation(sessions, own)
        state = await _state(sessions, uid)
        note = await _notifications(sessions)
        # 続けて別の変更を始めても、前の変更の内容は残っていない
        follow, _ = await say(sessions, uid, "ありがとうございます", {"intent": "other", "has_reservation_intent": False})

    text = _text(sent)
    for piece in (_label(_asked_day()), "16:00", "16:30", "上田", "メニュー"):
        assert piece in text, f"「{piece}」が無い: {text}"
    assert "変更" in text and "確認" in text, text
    for word in ("最初からやり直してください", "見本の誤り", "空き", "埋ま"):
        assert word not in text, f"「{word}」と書いている: {text}"
    assert moved.start_time.astimezone(JST) == _at(_asked_day(), "16:00")
    assert moved.menu_id == menus["muscle"]
    assert "日時は変更済み" in note and "見本の誤り" not in note, note
    assert state["mode"] == "idle", state
    assert not [key for key in state["draft"] if key.startswith("autopilot_change")], state["draft"]
    assert "最初からやり直してください" not in _text(follow), _text(follow)
