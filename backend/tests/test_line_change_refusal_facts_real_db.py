"""LINE自動予約：変更の候補の開始の刻みと、変更の「はい」で動かせなかったときに言う理由（本物の PostgreSQL）。

決めごと：
- D9・CD25・CD29：「空きがなくなりました」「埋まりました」は、本当に別の予約で埋まったときだけ。止めの理由も書かない（CD22）。
- CD88：変更の「はい」で動かせなかったときは、枠が取れなくなった／その予約がもう無い／それ以外で言い分ける。
- B1・Q35：院の側が先に取り消した・動かした予約は、黙って上書きせず、今の状態を伝える。
- 候補の開始は5分刻み（same_day_rule.LINE_MINUTE_STEP）。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest

from app.api import line
from app.models.reservation import Reservation
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import _at, _book, _buttons, _patient, _reservation, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_same_day_lead_real_db import _press_at, _say_at, _state
from tests.test_line_shorten_real_db import _stop

NOW = datetime(2026, 12, 24, 10, 15, tzinfo=JST)
DAY = date(2026, 12, 25)
_FULL = ("空きがなくなり", "埋まっ", "埋まり")


async def _asked_to_move(sessions, ids, to: str = "16:00"):
    """13:00（時田・60分）の予約を、同じ日の to へ動かす確認まで進める。"""
    uid, patient_id = await _patient(sessions)
    await _setup(sessions)
    own = await _book(sessions, patient_id, ids["tokita"], DAY, "13:00")
    sent, _ = await _say_at(
        sessions, uid, NOW, f"予約を{to}に変更したいです", {"intent": "change", "date": DAY.isoformat(), "time": to}
    )
    assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
    return uid, patient_id, own, sent


def _staff_does(sessions, reservation_id: int, **values):
    """「はい」を処理して、予約を動かす直前に、スタッフが画面でその予約を変える。"""
    original = line.reschedule_reservation

    async def after_the_staff(*args, **kwargs):
        async with sessions() as db:
            reservation = await db.get(Reservation, reservation_id)
            for name, value in values.items():
                setattr(reservation, name, value)
            await db.commit()
        return await original(*args, **kwargs)

    return patch("app.api.line.reschedule_reservation", new=after_the_staff)


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["もっと遅い時間にしたいです", "もう少し遅い時間に変更できますか"])
async def test_later_than_a_booking_at_an_odd_minute_is_offered_on_the_five_minute_grid(said):
    """スタッフが 10:01 開始で入れた予約。「もっと遅い時間に」の候補は 5分刻みにそろえる。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        await _book(sessions, patient_id, ids["tokita"], DAY, "10:01")
        await _say_at(sessions, uid, NOW, "予約の時間を変更したいです", {"intent": "change"})
        sent, _ = await _say_at(sessions, uid, NOW, said, {"intent": "change"})
        draft = (await _state(sessions, uid))["draft"]
    rows = (draft.get("autopilot_offer") or {}).get("candidates") or []
    assert rows, _text(sent)
    starts = [str(row.get("start") or row.get("start_time"))[:5] for row in rows]
    assert all(int(start[3:]) % 5 == 0 and start > "10:01" for start in starts), starts


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["休暇", "枠オサエ", "another_booking"])
async def test_a_slot_that_can_no_longer_be_taken_is_not_said_to_be_filled(why):
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, sent = await _asked_to_move(sessions, ids)
        if why == "another_booking":
            await _book(sessions, None, ids["tokita"], DAY, "16:00")
        else:
            await _stop(sessions, ids["tokita"], DAY, "16:00", "17:00", why)
        sent, _ = await _press_at(sessions, uid, NOW, sent, "はい")
        text, state = _text(sent), await _state(sessions, uid)
        kept = await _reservation(sessions, own)
    assert not any(word in text for word in _FULL) and why not in text, text
    assert "承れなくなりました" in text and "12/25(金) 16:00" in text, text
    assert kept.start_time.astimezone(JST) == _at(DAY, "13:00")
    rows = (state["draft"].get("autopilot_offer") or {}).get("candidates") or []
    assert rows and ("16:00", ids["tokita"]) not in [(row.get("start"), row.get("practitioner_id")) for row in rows], rows
    assert _buttons(sent)


@pytest.mark.asyncio
async def test_a_booking_the_staff_cancelled_at_the_same_moment_is_told_as_cancelled():
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, sent = await _asked_to_move(sessions, ids)
        with _staff_does(sessions, own, status="CANCELLED"):
            sent, _ = await _press_at(sessions, uid, NOW, sent, "はい")
        text, state = _text(sent), await _state(sessions, uid)
        kept = await _reservation(sessions, own)
    assert "13:00" in text and "すでにキャンセルされております" in text, text
    assert not any(word in text for word in _FULL) and "承れなくなりました" not in text, text
    assert state["mode"] == "idle" and kept.status == "CANCELLED"
    assert kept.start_time.astimezone(JST) == _at(DAY, "13:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("filled", [False, True])
async def test_a_booking_the_staff_moved_at_the_same_moment_is_not_overwritten(filled):
    """「はい」と同時に、スタッフが 13:00 を 18:00 に動かした。黙って 16:00 にせず、今の日時を伝えて聞き直す。

    filled：動かし先の 16:00 も、同時に別の予約で埋まった（枠が取れない話の前に、今の日時を伝える）。
    """
    async with clinic() as (sessions, ids):
        uid, _patient_id, own, sent = await _asked_to_move(sessions, ids)
        if filled:
            await _book(sessions, None, ids["tokita"], DAY, "16:00")
        with _staff_does(sessions, own, start_time=_at(DAY, "18:00"), end_time=_at(DAY, "19:00")):
            sent, _ = await _press_at(sessions, uid, NOW, sent, "はい")
        text, state = _text(sent), await _state(sessions, uid)
        kept = await _reservation(sessions, own)
        assert kept.start_time.astimezone(JST) == _at(DAY, "18:00"), text
        assert "18:00" in text and "変わっております" in text, text
        assert not any(word in text for word in _FULL), text
        if filled:
            assert state["mode"] != "idle"
            return
        # 今の予約を伝えて確認し直したので、もう一度「はい」なら動かす
        assert state["mode"] == "autopilot_change_confirm", text
        await _press_at(sessions, uid, NOW + timedelta(minutes=1), sent, "はい")
        assert (await _reservation(sessions, own)).start_time.astimezone(JST) == _at(DAY, "16:00")
