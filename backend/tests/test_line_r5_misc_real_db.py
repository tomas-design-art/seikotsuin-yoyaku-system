"""LINE自動予約：変更の確認に「はい」を受けた時点で動かし先が取れないとき、近い候補を案内する（正解 原則1・D14・D15・F2・D10・D11）。
本物の PostgreSQL と実際のメッセージ処理で固定する。

2026-12-20 の通しのテスト J40：12/24 11:00（時田）への変更の確認を出したあと、スタッフがその時間を止めた。「はい」と
答えた人に「先ほどご希望の枠が埋まってしまいました」とだけ返し、何が空いていないかも、近い空きも伝えなかった。
同じ場面の新しい予約（J39）は「12/17(木) 11:00〜は時田の空きがございません」＋候補のボタンを出していた。

決めごと：
  - 原則1・D15：「はい」の時点で枠を確かめ直し、取れなければ予約は動かさない
  - D14（変更の F12 と同じ）：候補の前に、何時が・誰が空いていないかを伝える。止めの理由は書かない（CD22）
  - D10・D11：近い空きを、押して選べるボタンで3つまで。ボタンには開始・担当・分数を出す
  - F2：担当を勝手に変えない（今の担当の枠が先頭。別の担当へ動くのは、本人がその枠を選んで「はい」と言ったときだけ）
  - D18・CD53：動かし先が今日なら今日のうちだけ。無ければ何日かを聞く
枠の問題でないとき（予約がもう無い・プログラムの誤り）は「空きが無い」「埋まった」と言わない（Claude Code が決めたこと。
根拠は D9：事実でない理由を書かない／I1・I3：進められないときは、やり直しの案内）。

文面で見るのは、決めごとで中身が決まっているもの（何時が・誰が・理由を書かない）だけ。あとは予約ボードと会話の状態を見る。
"""
from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.date_override import DateOverride
from app.models.notification_log import NotificationLog
from app.models.patient import Patient
from app.models.reservation import Reservation
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _reserve
from tests.test_line_change_cancel_real_db import _at, _buttons, _day, _reservation, _set_state, _state, clinic, tap
from tests.test_line_change_shorten_real_db import _change, _no_tomorrow
from tests.test_line_change_shorten_real_db import _ready as _today_ready
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_r5_confirm_real_db import _change_to_16, _label, _ready
from tests.test_line_same_day_lead_real_db import TODAY, _now, _press_at, _say_at, _set_state_at, _tap_at
from tests.test_line_same_day_lead_real_db import _state as _today_state
from tests.test_line_shorten_real_db import _stop

_YES = "action=confirm&form=change&answer=yes"
_START_OVER = "最初からやり直してください"
# 事実でない言い方（スタッフが止めたのは「埋まった」のではない・D9）と、止めの理由（CD22）
_NEVER_SAID = ("埋ま", "満席", "いっぱい", "枠オサエ", "時間休", "休暇", "不在")


def _labels(sent: list[dict]) -> list[str]:
    return [str(button.get("label") or "") for button in _buttons(sent)]


def _candidates(state: dict) -> list[dict]:
    return (state["draft"].get("autopilot_offer") or {}).get("candidates") or []


def _far_day() -> date:
    """今の予約（_day()）とは別の日。"""
    return _day(12)


async def _stop_all_day(sessions, ids, day: date) -> None:
    for name in ("tokita", "ueda"):
        await _stop(sessions, ids[name], day, "09:00", "21:00", "枠オサエ")


async def _waiting_for_yes(sessions, uid, own: int, practitioner_id: int, day: date, start: str, minutes: int, **draft) -> None:
    """変更の確認（はい／いいえ）を出してある所。"""
    begin = _at(day, start)
    await _set_state(sessions, uid, "autopilot_change_confirm", {
        "autopilot_change_reservation_id": own,
        "autopilot_change_start_time_iso": begin.isoformat(),
        "autopilot_change_end_time_iso": (begin + timedelta(minutes=minutes)).isoformat(),
        "autopilot_change_practitioner_id": practitioner_id,
        "autopilot_change_practitioner_name": "見本 時田",
        **draft,
    })


async def _notifications(sessions) -> str:
    async with sessions() as db:
        return "\n".join((await db.execute(select(NotificationLog.message))).scalars().all())


def _assert_says_what_is_not_free(sent, *, day: date, start: str, practitioner: str) -> None:
    """何日の何時が・誰が空いていないかを伝え、事実でない言い方と止めの理由を書かない（D14・D9・CD22）。"""
    text = _text(sent)
    for piece in (_label(day), f"{start}〜", practitioner, "空きがございません"):
        assert piece in text, f"「{piece}」が無い: {text}"
    for word in _NEVER_SAID:
        assert word not in text, f"「{word}」と書いている: {text}"


# ─── 取れなくなった枠：近い候補を出す ───


@pytest.mark.asyncio
async def test_a_stop_after_the_confirmation_offers_nearby_slots_and_keeps_the_reservation():
    """J40：確認のあとに時田の 16:00〜17:00 が止められた。「はい」→ 予約はそのまま・何が空いていないか・近い空きのボタン。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own, confirm = await _change_to_16(sessions, uid, patient_id, ids, menus, day)
        await _stop(sessions, ids["tokita"], day, "16:00", "17:00", "枠オサエ")
        sent, _ = await press(sessions, uid, confirm, "はい")
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    _assert_says_what_is_not_free(sent, day=day, start="16:00", practitioner="時田")
    assert untouched.start_time.astimezone(JST) == _at(day, "13:00")
    assert untouched.practitioner_id == ids["tokita"]
    assert state["mode"] == "autopilot_change_datetime"

    candidates = _candidates(state)
    assert 1 <= len(candidates) <= 3
    assert candidates[0]["practitioner_id"] == ids["tokita"], "今の担当の枠が先頭（F2・D2）"
    assert all(candidate["date"] == day.isoformat() for candidate in candidates)
    assert all("14:00" <= candidate["start"] <= "18:00" for candidate in candidates), f"16:00 の近くでない: {candidates}"
    assert not any(c["start"] == "16:00" and c["practitioner_id"] == ids["tokita"] for c in candidates)
    # ボタンに、開始・担当・分数が出る
    assert len(_labels(sent)) == len(candidates)
    for label, candidate in zip(_labels(sent), candidates):
        assert candidate["start"] in label and "60分" in label, label
        assert ("時田" if candidate["practitioner_id"] == ids["tokita"] else "上田") in label, label


@pytest.mark.asyncio
async def test_picking_an_offered_slot_after_the_stop_finishes_the_change():
    """出し直した候補を押す → その枠の確認 →「はい」で、その枠に動く（D8）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own, confirm = await _change_to_16(sessions, uid, patient_id, ids, menus, day)
        await _stop(sessions, ids["tokita"], day, "16:00", "17:00", "時間休")
        offered, _ = await press(sessions, uid, confirm, "はい")
        first = _candidates(await _state(sessions, uid))[0]
        again, _ = await press(sessions, uid, offered, _labels(offered)[0])
        before = await _reservation(sessions, own)
        await press(sessions, uid, again, "はい")
        moved = await _reservation(sessions, own)

    assert first["start"] in _text(again)
    assert before.start_time.astimezone(JST) == _at(day, "13:00"), "選んだだけでは動かさない（原則1）"
    assert moved.start_time.astimezone(JST) == _at(day, first["start"])
    assert moved.end_time - moved.start_time == timedelta(minutes=60)
    assert moved.practitioner_id == first["practitioner_id"] == ids["tokita"]


@pytest.mark.asyncio
async def test_another_booking_in_the_slot_is_answered_the_same_way_without_naming_anyone():
    """確認のあとに別の人の予約が入った（P1）。同じ案内をし、その人の名前は返事にも通知にも出さない。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own, confirm = await _change_to_16(sessions, uid, patient_id, ids, menus, day)
        async with sessions() as db:
            other = Patient(name="見本 花子")
            db.add(other)
            await db.commit()
            other_id = other.id
        await _reserve(sessions, other_id, ids["tokita"], day, "16:30", 60)
        sent, _ = await press(sessions, uid, confirm, "はい")
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)
        notices = await _notifications(sessions)

    _assert_says_what_is_not_free(sent, day=day, start="16:00", practitioner="時田")
    assert "花子" not in _text(sent) and "花子" not in notices
    assert 1 <= len(_buttons(sent)) <= 3
    assert _candidates(state)[0]["practitioner_id"] == ids["tokita"]
    assert untouched.start_time.astimezone(JST) == _at(day, "13:00")


@pytest.mark.asyncio
async def test_a_change_to_another_practitioner_only_offers_that_practitioner():
    """本人が上田への変更を頼んでいた：上田が止められたら、上田の近い枠だけを出す（元の担当へ黙って戻さない・F2）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _waiting_for_yes(sessions, uid, own, ids["ueda"], day, "16:00", 60)
        await _stop(sessions, ids["ueda"], day, "16:00", "17:00", "休暇")
        sent = await tap(sessions, uid, _YES)
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    _assert_says_what_is_not_free(sent, day=day, start="16:00", practitioner="上田")
    assert _candidates(state) and {c["practitioner_id"] for c in _candidates(state)} == {ids["ueda"]}
    assert untouched.practitioner_id == ids["tokita"]


@pytest.mark.asyncio
async def test_when_the_requested_practitioner_has_nothing_left_that_day_it_says_so():
    """上田への変更を頼んでいて、上田がその日まるごと止められた：上田が空いていないと伝え、時田の枠を勝手に出さない（F2・F12）。"""
    async with clinic() as (sessions, ids):
        day = _far_day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _waiting_for_yes(sessions, uid, own, ids["ueda"], day, "16:00", 60)
        await _stop(sessions, ids["ueda"], day, "09:00", "21:00", "休暇")
        sent = await tap(sessions, uid, _YES)
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    text = _text(sent)
    assert _label(day) in text and "上田の空きがございません" in text, text
    assert not any(word in text for word in _NEVER_SAID), text
    assert _candidates(state) == []
    assert state["mode"] == "autopilot_change_datetime"
    assert (untouched.practitioner_id, untouched.start_time.astimezone(JST)) == (ids["tokita"], _at(_day(), "13:00"))


@pytest.mark.asyncio
async def test_the_refused_slot_itself_is_never_offered_again():
    """予約を動かす処理が断った枠は、空きの検索では空いて見えても、候補に出さない（「16:00は空いていない・16:00はいかが」を防ぐ）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        _own, confirm = await _change_to_16(sessions, uid, patient_id, ids, menus, day)
        refused = AsyncMock(side_effect=HTTPException(status_code=409, detail="予約が競合しています: 見本 花子(16:00-17:00)"))
        with patch("app.api.line.reschedule_reservation", new=refused):
            sent, _ = await press(sessions, uid, confirm, "はい")
        state = await _state(sessions, uid)

    _assert_says_what_is_not_free(sent, day=day, start="16:00", practitioner="時田")
    assert "花子" not in _text(sent)
    assert _candidates(state)
    assert not any(c["start"] == "16:00" and c["practitioner_id"] == ids["tokita"] for c in _candidates(state))


@pytest.mark.asyncio
async def test_a_change_of_menu_and_length_survives_the_reoffer():
    """メニューの変更つきの確認（保険延長・30分）でも同じ。候補は30分で、選んで「はい」と答えるとメニューも変わる（F6・F7）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _waiting_for_yes(
            sessions, uid, own, ids["tokita"], day, "16:00", 30,
            autopilot_change_menu_kind="insurance",
            autopilot_change_menu_id=menus["extension"],
            autopilot_change_menu_name="保険延長",
        )
        await _stop(sessions, ids["tokita"], day, "16:00", "16:30", "枠オサエ")
        offered = await tap(sessions, uid, _YES)
        first = _candidates(await _state(sessions, uid))[0]
        untouched = await _reservation(sessions, own)
        again, _ = await press(sessions, uid, offered, _labels(offered)[0])
        await press(sessions, uid, again, "はい")
        moved = await _reservation(sessions, own)

    _assert_says_what_is_not_free(offered, day=day, start="16:00", practitioner="時田")
    assert all("30分" in label for label in _labels(offered)), _labels(offered)
    assert (untouched.menu_id, untouched.start_time.astimezone(JST)) == (menus["muscle"], _at(day, "13:00"))
    assert "保険延長" in _text(again), _text(again)
    assert moved.menu_id == menus["extension"]
    assert moved.start_time.astimezone(JST) == _at(day, first["start"])
    assert moved.end_time - moved.start_time == timedelta(minutes=30)


# ─── その日に出せる枠が1つも無い ───


@pytest.mark.asyncio
async def test_when_the_whole_day_is_gone_it_says_what_is_not_free_and_asks_for_another_time():
    """動かし先の日が2人とも止められた：何時が・誰が空いていないかと、その日に枠が無いことを伝えて、ほかの日時を聞く。"""
    async with clinic() as (sessions, ids):
        day = _far_day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _waiting_for_yes(sessions, uid, own, ids["tokita"], day, "16:00", 60)
        await _stop_all_day(sessions, ids, day)
        sent = await tap(sessions, uid, _YES)
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    _assert_says_what_is_not_free(sent, day=day, start="16:00", practitioner="時田")
    assert "日時" in _text(sent) and _text(sent).rstrip().endswith("？"), _text(sent)
    assert _candidates(state) == []
    assert state["mode"] == "autopilot_change_datetime"
    # 続けて「30分でも」と言われたときの起点（F13・CD54）
    wanted = state["draft"]["autopilot_change_wanted"]
    assert (wanted["date"], wanted["time"], wanted["minutes"]) == (day.isoformat(), "16:00", 60)
    assert "autopilot_change_start_time_iso" not in state["draft"], "取れなかった確認が残っている"
    assert untouched.start_time.astimezone(JST) == _at(_day(), "13:00")


@pytest.mark.asyncio
async def test_a_day_that_became_a_closed_day_is_called_a_closed_day():
    """動かし先の日が休診になっていた：「空きがございません」でなく、休診のことを伝える（X7）。"""
    async with clinic() as (sessions, ids):
        day = _far_day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _waiting_for_yes(sessions, uid, own, ids["tokita"], day, "16:00", 60)
        async with sessions() as db:
            db.add(DateOverride(date=day, is_open=False, label="臨時休診"))
            await db.commit()
        sent = await tap(sessions, uid, _YES)
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    text = _text(sent)
    assert _label(day) in text and "臨時休診" in text, text
    assert "埋ま" not in text and "空きがございません" not in text, text
    assert state["mode"] == "autopilot_change_datetime"
    assert untouched.start_time.astimezone(JST) == _at(_day(), "13:00")


# ─── 動かし先が今日（D18・CD53） ───


async def _confirm_today_3pm(sessions, uid) -> list[dict]:
    sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の15時に変更したいです", _change(TODAY, "15:00"))
    assert (await _today_state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
    return sent


@pytest.mark.asyncio
async def test_a_stop_on_today_offers_only_todays_slots():
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _today_ready(sessions, ids)
        confirm = await _confirm_today_3pm(sessions, uid)
        await _stop(sessions, ids["tokita"], TODAY, "15:00", "16:00", "枠オサエ")
        sent, _ = await _press_at(sessions, uid, _now(10, 16), confirm, "はい")
        state = await _today_state(sessions, uid)
        untouched = await _reservation(sessions, own)

    _assert_says_what_is_not_free(sent, day=TODAY, start="15:00", practitioner="時田")
    assert _candidates(state) and {c["date"] for c in _candidates(state)} == {TODAY.isoformat()}
    assert _no_tomorrow(_text(sent)), _text(sent)
    assert untouched.start_time.astimezone(JST).date() == TODAY + timedelta(days=1)


@pytest.mark.asyncio
async def test_a_stop_on_a_near_start_is_not_blamed_on_the_fifteen_minutes():
    """10:15 に 10:30 への前倒しを確かめ、止められ、10:16 に「はい」。確認から15分たっていないので受けられる時刻（CD33）。

    取れない理由は「空いていない」なので、そう伝える（「お時間が近い」と言わない・D14・D9）。
    """
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _today_ready(sessions, ids)
        confirm, _ = await _say_at(sessions, uid, _now(10, 15), "今日の10時半に変更したいです", _change(TODAY, "10:30"))
        assert (await _today_state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(confirm)
        await _stop(sessions, ids["tokita"], TODAY, "10:30", "11:30", "枠オサエ")
        sent, _ = await _press_at(sessions, uid, _now(10, 16), confirm, "はい")
        state = await _today_state(sessions, uid)
        untouched = await _reservation(sessions, own)

    _assert_says_what_is_not_free(sent, day=TODAY, start="10:30", practitioner="時田")
    assert _candidates(state) and all(c["start"] > "10:30" for c in _candidates(state))
    assert _no_tomorrow(_text(sent)), _text(sent)
    assert untouched.start_time.astimezone(JST).date() == TODAY + timedelta(days=1)


@pytest.mark.asyncio
async def test_a_stop_on_all_of_today_asks_which_day_without_offering_tomorrow():
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _today_ready(sessions, ids)
        confirm = await _confirm_today_3pm(sessions, uid)
        await _stop_all_day(sessions, ids, TODAY)
        sent, _ = await _press_at(sessions, uid, _now(10, 16), confirm, "はい")
        state = await _today_state(sessions, uid)
        untouched = await _reservation(sessions, own)

    text = _text(sent)
    assert "本日はご案内できる枠がございません" in text and "何日" in text, text
    assert _no_tomorrow(text) and "埋ま" not in text, text
    assert _candidates(state) == [] and state["mode"] == "autopilot_change_datetime"
    assert untouched.start_time.astimezone(JST).date() == TODAY + timedelta(days=1)


# ─── 枠の問題ではないとき ───


@pytest.mark.parametrize("gone", ["cancelled", "deleted"])
@pytest.mark.asyncio
async def test_a_reservation_that_is_gone_is_not_called_a_full_slot(gone):
    """確認のあとに、動かす予約そのものがスタッフの側で取り消された・消された：枠の話をせず、予約が見つからないことを伝える。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own, confirm = await _change_to_16(sessions, uid, patient_id, ids, menus, day)
        async with sessions() as db:
            row = await db.get(Reservation, own)
            if gone == "cancelled":
                row.status = "CANCELLED"
            else:
                await db.delete(row)
            await db.commit()
        sent, _ = await press(sessions, uid, confirm, "はい")
        state = await _state(sessions, uid)

    text = _text(sent)
    # 院の側で取り消した予約は、取り消されていることを伝える（B1・Q35）。消えた・始まった予約は見つからないと伝える
    said = "すでにキャンセルされております" if gone == "cancelled" else "ご予約が見つかりません"
    assert said in text, text
    assert "埋ま" not in text and "空き" not in text, text
    assert _buttons(sent) == []
    assert state["mode"] == "idle"
    assert "autopilot_change_reservation_id" not in state["draft"]


@pytest.mark.asyncio
async def test_a_server_error_is_not_called_a_full_slot():
    """予約を動かす処理がプログラムの誤りで失敗した：「埋まった」「空きが無い」と言わず、やり直しの案内（I1）と通知。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own, confirm = await _change_to_16(sessions, uid, patient_id, ids, menus, day)
        broken = AsyncMock(side_effect=HTTPException(status_code=500, detail="見本 花子 の記録でエラー"))
        with patch("app.api.line.reschedule_reservation", new=broken):
            sent, _ = await press(sessions, uid, confirm, "はい")
        untouched = await _reservation(sessions, own)
        notices = await _notifications(sessions)

    text = _text(sent)
    assert _START_OVER in text, text
    assert "埋ま" not in text and "空き" not in text, text
    assert "花子" not in text and "花子" not in notices
    assert "変更" in notices, "スタッフに通知が残っていない"
    assert untouched.start_time.astimezone(JST) == _at(day, "13:00")


@pytest.mark.asyncio
async def test_a_menu_switch_that_fails_after_the_move_is_not_called_a_full_slot():
    """日時は動かせたが、メニューの切り替えで失敗した：枠は取れているので「埋まった」と言わない。通知に、日時は動いたと残す。

    以前は「最初からやり直してください」とだけ返す形で固定していた。日時が変わったことが患者さんに伝わらないので、
    事実を伝える形に書き直した（D9：事実を伝える・2026-12-24）。
    """
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _waiting_for_yes(
            sessions, uid, own, ids["tokita"], day, "16:00", 60,
            autopilot_change_menu_kind="insurance",
            autopilot_change_menu_id=menus["extension"],
            autopilot_change_menu_name="保険延長",
        )
        broken = AsyncMock(side_effect=HTTPException(status_code=400, detail="メニューを変えられません"))
        with patch("app.api.line.change_reservation_menu", new=broken):
            sent = await tap(sessions, uid, _YES)
        moved = await _reservation(sessions, own)
        notices = await _notifications(sessions)

    text = _text(sent)
    assert moved.start_time.astimezone(JST) == _at(day, "16:00")
    assert "埋ま" not in text and "空き" not in text, text
    assert _label(day) in text and "16:00" in text and "変更いたしました" in text, text
    assert "メニュー" in text and "医院で確認" in text, text
    assert _START_OVER not in text, text
    assert "日時は変更済み" in notices, notices


@pytest.mark.asyncio
async def test_a_broken_draft_is_not_called_a_full_slot():
    """控えの日時が壊れていて読めない：枠の話をせず、やり直しの案内（I1）。予約は動かさない。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], day, "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _waiting_for_yes(
            sessions, uid, own, ids["tokita"], day, "16:00", 60, autopilot_change_end_time_iso="読めない値"
        )
        sent = await tap(sessions, uid, _YES)
        untouched = await _reservation(sessions, own)

    text = _text(sent)
    assert _START_OVER in text, text
    assert "埋ま" not in text and "空き" not in text, text
    assert untouched.start_time.astimezone(JST) == _at(day, "13:00")


# ─── 本人が別の担当への変更を頼んでいて、その担当の枠が無い：取れなかった変更先を覚えておく（F13・CD54・CD13） ───

_SHORTER_ASKED = "30分でもだめですか？"
_SHORTER = {"intent": "change", "has_reservation_intent": True, "duration_minutes": 30}


async def _leave_forty_minutes(sessions, practitioner_id: int, day: date, start: str, end: str) -> None:
    """その日、start〜end だけ空いている（60分は入らず、30分なら入る）。"""
    await _stop(sessions, practitioner_id, day, "09:00", start, "休暇")
    await _stop(sessions, practitioner_id, day, end, "21:00", "休暇")


@pytest.mark.parametrize("moment", ["yes", "first"])
@pytest.mark.asyncio
async def test_thirty_minutes_after_the_requested_practitioner_was_refused_starts_from_the_refused_slot(moment):
    """上田の 1/4 16:00・60分が取れない →「30分でもだめですか？」：取れなかった変更先から、上田の30分へまとめて変える確認（F13）。

    直す前は取れなかった変更先を忘れ、今の予約（時田・別の日）を30分に縮める確認を出していた。
    「はい」の時点（yes）は、取れなかった変更先から30分で探す。最初に言われた時点（first）は、いちばん長く取れる40分を
    案内している（D21）ので、30分に直して確認し直す。
    """
    async with clinic() as (sessions, ids):
        day = _far_day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _leave_forty_minutes(sessions, ids["ueda"], day, "16:00", "16:40")
        if moment == "yes":
            await _waiting_for_yes(sessions, uid, own, ids["ueda"], day, "16:00", 60)
            refused = await tap(sessions, uid, _YES)
        else:
            await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
            refused, _ = await say(
                sessions, uid, "上田先生で1月4日の16時に変更してください", _change(day, "16:00", practitioner="上田")
            )
        after_refusal = await _state(sessions, uid)
        sent, _ = await say(sessions, uid, _SHORTER_ASKED, _SHORTER)
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    if moment == "yes":
        # 何時が・誰が・何分で空いていないかを伝える（D14）。40分は空いているので、分数を書かずに言い切らない（CD39）
        _assert_says_what_is_not_free(refused, day=day, start="16:00", practitioner="上田")
        assert "60分" in _text(refused), _text(refused)
    else:
        # 短い枠しか空いていないという事情を伝える（D23）
        assert f"{day.month}/{day.day}(" in _text(refused), _text(refused)
        assert "上田先生は、もう16:00から40分しか空いておりません" in _text(refused), _text(refused)
    assert _candidates(after_refusal) == []

    draft = state["draft"]
    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert draft["autopilot_change_start_time_iso"] == _at(day, "16:00").isoformat(), draft
    assert draft["autopilot_change_end_time_iso"] == _at(day, "16:30").isoformat(), draft
    assert draft["autopilot_change_practitioner_id"] == ids["ueda"]
    assert "16:00" in _text(sent) and ("30分" in _text(sent) or "16:30" in _text(sent)), _text(sent)
    assert (untouched.practitioner_id, untouched.start_time.astimezone(JST)) == (ids["tokita"], _at(_day(), "13:00"))


@pytest.mark.asyncio
async def test_thirty_minutes_after_the_requested_practitioner_was_refused_today_stays_today():
    """同じことが今日：「30分でも」→ 今日の上田の30分。明日の今の予約を縮める話にしない（F13・D18・CD53）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _today_ready(sessions, ids)
        begin = _now(15, 0)
        await _set_state_at(sessions, uid, _now(10, 14), "autopilot_change_confirm", {
            "autopilot_change_reservation_id": own,
            "autopilot_change_start_time_iso": begin.isoformat(),
            "autopilot_change_end_time_iso": (begin + timedelta(minutes=60)).isoformat(),
            "autopilot_change_practitioner_id": ids["ueda"],
            "autopilot_change_practitioner_name": "見本 上田",
            "autopilot_change_announced_at": _now(10, 14).isoformat(),
        })
        await _leave_forty_minutes(sessions, ids["ueda"], TODAY, "15:00", "15:40")
        refused = await _tap_at(sessions, uid, _now(10, 16), _YES)
        sent, _ = await _say_at(sessions, uid, _now(10, 17), _SHORTER_ASKED, _SHORTER)
        state = await _today_state(sessions, uid)
        untouched = await _reservation(sessions, own)

    _assert_says_what_is_not_free(refused, day=TODAY, start="15:00", practitioner="上田")
    draft = state["draft"]
    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert draft["autopilot_change_start_time_iso"] == begin.isoformat(), draft
    assert draft["autopilot_change_end_time_iso"] == (begin + timedelta(minutes=30)).isoformat(), draft
    assert draft["autopilot_change_practitioner_id"] == ids["ueda"]
    assert untouched.start_time.astimezone(JST).date() == TODAY + timedelta(days=1)


@pytest.mark.asyncio
async def test_pressing_the_length_button_after_the_refusal_is_about_the_current_reservation():
    """断ったあとの［施術時間を変更したい］は、今の予約の施術時間の話（F6・F7）。取れなかった変更先は持ち越さない。"""
    async with clinic() as (sessions, ids):
        day = _far_day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _leave_forty_minutes(sessions, ids["ueda"], day, "16:00", "16:40")
        await _waiting_for_yes(sessions, uid, own, ids["ueda"], day, "16:00", 60)
        refused = await tap(sessions, uid, _YES)
        await press(sessions, uid, refused, next(label for label in _labels(refused) if "施術時間" in label))
        sent, _ = await say(sessions, uid, "30分でお願いします", _SHORTER)
        state = await _state(sessions, uid)

    draft = state["draft"]
    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert draft["autopilot_change_start_time_iso"] == _at(_day(), "13:00").isoformat(), draft
    assert draft["autopilot_change_practitioner_id"] == ids["tokita"]


@pytest.mark.asyncio
async def test_a_time_only_answer_after_the_refusal_stays_on_the_refused_day():
    """「1/4 16:00〜は上田の空きがございません」→「17時は？」：1/4 の17時の、上田先生の話。今の予約の日へ動かさない（E4・CD13）。

    以前は、頼まれた担当を忘れて今の担当（時田）で確認を出す形で固定していた。言われていない担当は変更の下書きの値のまま
    （原則1・F2・CD88）なので、17時は上田先生が空いている形に書き直した（2026-12-24）。
    """
    async with clinic() as (sessions, ids):
        day = _far_day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _stop(sessions, ids["ueda"], day, "09:00", "17:00", "枠オサエ")
        await _waiting_for_yes(sessions, uid, own, ids["ueda"], day, "16:00", 60)
        await tap(sessions, uid, _YES)
        sent, _ = await say(sessions, uid, "17時は空いてますか？", {"intent": "change", "has_reservation_intent": True, "time": "17:00"})
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert state["draft"]["autopilot_change_start_time_iso"] == _at(day, "17:00").isoformat(), _text(sent)
    assert state["draft"]["autopilot_change_practitioner_id"] == ids["ueda"], _text(sent)
    assert _label(day) in _text(sent) and "上田" in _text(sent), _text(sent)


# ─── 「はい」が遅れて届き、動かし先の開始が過ぎた・近すぎた（CD29・CD33）：頼まれた内容のまま案内し直す（原則1・F2） ───


async def _yes_after_the_start_passed(sessions, uid, own, practitioner_id: int, menus) -> list[dict]:
    """10:15 に「今日10:30・30分・保険延長」への変更を確かめ、「はい」が 10:31 に届いた。"""
    begin = _now(10, 30)
    await _set_state_at(sessions, uid, _now(10, 14), "autopilot_change_confirm", {
        "autopilot_change_reservation_id": own,
        "autopilot_change_start_time_iso": begin.isoformat(),
        "autopilot_change_end_time_iso": (begin + timedelta(minutes=30)).isoformat(),
        "autopilot_change_practitioner_id": practitioner_id,
        "autopilot_change_practitioner_name": "見本 上田",
        "autopilot_change_menu_kind": "insurance",
        "autopilot_change_menu_id": menus["extension"],
        "autopilot_change_menu_name": "保険延長",
        "autopilot_change_announced_at": _now(10, 15).isoformat(),
    })
    return await _tap_at(sessions, uid, _now(10, 31), _YES)


@pytest.mark.asyncio
async def test_a_late_yes_is_reoffered_with_the_requested_practitioner_length_and_menu():
    """上田・30分・保険延長への変更だった：案内し直しも上田・30分で、選んで「はい」と答えるとメニューも変わる。

    直す前は、今の予約の中身（時田・60分・元のメニュー）で案内し直し、頼まれた担当・分数・メニューを捨てていた。
    """
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, menus = await _today_ready(sessions, ids)
        offered = await _yes_after_the_start_passed(sessions, uid, own, ids["ueda"], menus)
        candidates = _candidates(await _today_state(sessions, uid))
        untouched = await _reservation(sessions, own)
        again, _ = await _press_at(sessions, uid, _now(10, 32), offered, _labels(offered)[0])
        await _press_at(sessions, uid, _now(10, 33), again, "はい")
        moved = await _reservation(sessions, own)

    assert "お時間が近くなりました" in _text(offered), _text(offered)
    assert candidates and {c["practitioner_id"] for c in candidates} == {ids["ueda"]}, candidates
    assert {c["date"] for c in candidates} == {TODAY.isoformat()}
    assert all(c["start"] >= "10:46" for c in candidates), candidates
    assert (untouched.practitioner_id, untouched.menu_id) == (ids["tokita"], menus["muscle"])
    assert "保険延長" in _text(again), _text(again)
    assert (moved.practitioner_id, moved.menu_id) == (ids["ueda"], menus["extension"])
    assert moved.start_time.astimezone(JST).strftime("%H:%M") == candidates[0]["start"]
    assert moved.end_time - moved.start_time == timedelta(minutes=30)


@pytest.mark.asyncio
async def test_a_late_yes_with_nothing_left_for_the_requested_practitioner_says_whose_slots_are_gone():
    """上田の今日の枠がもう無い：誰の枠が無いかを伝え、時田の枠も明日の枠も勝手に出さない（D14・F2・CD53）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, menus = await _today_ready(sessions, ids)
        await _stop(sessions, ids["ueda"], TODAY, "10:35", "21:00", "休暇")
        sent = await _yes_after_the_start_passed(sessions, uid, own, ids["ueda"], menus)
        state = await _today_state(sessions, uid)
        untouched = await _reservation(sessions, own)

    text = _text(sent)
    assert "お時間が近くなりました" in text and "上田" in text and "ございません" in text, text
    assert not any(word in text for word in _NEVER_SAID), text
    assert _candidates(state) == [] and state["mode"] == "autopilot_change_datetime"
    # 続けて「30分でも」「やっぱり明日」と言われたときの起点（F13・CD53）
    assert state["draft"]["autopilot_change_wanted"]["practitioner_id"] == ids["ueda"]
    assert untouched.practitioner_id == ids["tokita"]


@pytest.mark.asyncio
async def test_a_late_yes_for_a_reservation_that_is_gone_leaves_no_draft():
    """動かす予約がもう取り消されていた：取り消されていることを伝え、変更の下書きを残さない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, menus = await _today_ready(sessions, ids)
        async with sessions() as db:
            (await db.get(Reservation, own)).status = "CANCELLED"
            await db.commit()
        sent = await _yes_after_the_start_passed(sessions, uid, own, ids["ueda"], menus)
        state = await _today_state(sessions, uid)

    assert "すでにキャンセルされております" in _text(sent), _text(sent)
    assert state["mode"] == "idle"
    assert "autopilot_change_reservation_id" not in state["draft"]


@pytest.mark.asyncio
async def test_thirty_minutes_after_naming_a_practitioner_during_the_confirmation_starts_from_that_practitioner():
    """今日 15:00 の確認の途中で「やっぱり上田先生で」→ 60分は入らない →「30分でも」は、上田の今日 15:00・30分の確認（F13・CD54）。

    直す前は、取れなかった変更先を残しておらず、明日の今の予約（時田）を30分に短くする確認になっていた。
    """
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, _menus = await _today_ready(sessions, ids)
        await _confirm_today_3pm(sessions, uid)
        await _leave_forty_minutes(sessions, ids["ueda"], TODAY, "15:00", "15:40")
        named, _ = await _say_at(
            sessions, uid, _now(10, 16), "やっぱり上田先生でお願いします",
            {"intent": "change", "has_reservation_intent": True, "practitioner": "上田"},
        )
        sent, _ = await _say_at(sessions, uid, _now(10, 17), "30分でもだめですか？", _SHORTER)
        state = await _today_state(sessions, uid)
        untouched = await _reservation(sessions, own)

    assert "上田" in _text(named) and "ございません" in _text(named), _text(named)
    draft = state["draft"]
    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert draft["autopilot_change_start_time_iso"] == _at(TODAY, "15:00").isoformat()
    assert draft["autopilot_change_end_time_iso"] == _at(TODAY, "15:30").isoformat()
    assert draft["autopilot_change_practitioner_id"] == ids["ueda"]
    assert untouched.practitioner_id == ids["tokita"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, start, practitioner",
    [
        ("16時に変更してください", "16:00", None),
        ("16時に上田先生に変更してください", "16:00", "上田"),
        ("にしてください", None, None),
        ("の午後に変更したいです", None, None),
    ],
)
async def test_a_change_to_a_closed_day_says_it_is_closed(words, start, practitioner):
    """休診日への変更を頼まれた：休診日と伝える。「埋まりました」「担当の空きがございません」と言わない（X7・B1・Q27）。

    直す前は、「はい」の時点でだけ休診日と伝え、最初に頼まれた所では「候補枠が直前に埋まりました」（時刻あり）・
    日付をもう一度聞く（日だけ）・「そのお時間帯は空きがございません」（午後）と返していた。
    """
    async with clinic() as (sessions, ids):
        day = _far_day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        async with sessions() as db:
            db.add(DateOverride(date=day, is_open=False, label="臨時休診"))
            await db.commit()
        extra = {"practitioner": practitioner} if practitioner else {}
        sent, _ = await say(sessions, uid, f"{day.month}月{day.day}日{words}", _change(day, start, **extra))
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    text = _text(sent)
    assert "休診" in text and _label(day) in text, text
    assert "空きがございません" not in text and not any(word in text for word in _NEVER_SAID), text
    assert _candidates(state) == [] and state["mode"] == "autopilot_change_datetime"
    assert untouched.start_time.astimezone(JST) == _at(_day(), "13:00")


@pytest.mark.asyncio
async def test_a_change_to_a_day_without_any_slot_says_what_is_not_free():
    """最初に頼まれた日に1枠も無い：「はい」の時点と同じく、何時が・誰が空いていないかを伝えて日時を聞き直す（F12・P26 の A08）。

    直す前は「候補枠が直前に埋まりました」と返していた。候補はまだ出しておらず、埋まったとも限らない（D9）。
    """
    async with clinic() as (sessions, ids):
        day = _far_day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        await _stop_all_day(sessions, ids, day)
        sent, _ = await say(sessions, uid, f"{day.month}月{day.day}日の16時に変更してください", _change(day, "16:00"))
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    _assert_says_what_is_not_free(sent, day=day, start="16:00", practitioner="時田")
    assert "日時" in _text(sent), _text(sent)
    assert _candidates(state) == [] and state["mode"] == "autopilot_change_datetime"
    assert state["draft"]["autopilot_change_wanted"]["date"] == day.isoformat()
    assert untouched.start_time.astimezone(JST) == _at(_day(), "13:00")


@pytest.mark.asyncio
async def test_a_rewording_that_drops_who_and_when_is_rejected():
    """何日の何時が・誰が・何分では空いていないかは、言い回しを整えた文から消えていたら使わない（D14・D9）。"""
    plans = []

    async def _capture(plan):
        plans.append(plan)
        return plan.render()

    async with clinic() as (sessions, ids):
        day = _far_day()
        uid, patient_id, menus = await _ready(sessions, ids)
        own = await _reserve(sessions, patient_id, ids["tokita"], _day(), "13:00", 60, menus["muscle"], menus["self_pay_color"])
        await _set_state(sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": own})
        await _stop(sessions, ids["ueda"], day, "09:00", "21:00", "休暇")
        with patch("app.api.line.compose_from_plan", _capture):
            await say(
                sessions, uid, f"{day.month}月{day.day}日の16時に上田先生に変更してください",
                _change(day, "16:00", practitioner="上田"),
            )

    plan = plans[-1]
    whole = plan.render()
    assert not plan.rejects(whole), plan.rejects(whole)
    for fact in (f"{_label(day)} 16:00", "見本 上田", "60分"):
        assert fact in whole
        assert plan.rejects(whole.replace(fact, "")), f"「{fact}」が消えても通る"
