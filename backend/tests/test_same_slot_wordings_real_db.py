"""確認への返事と、スタッフの画面の予約が同時に来たとき、言い方によって予約の守りが変わらない（本物の PostgreSQL）。

正解は docs/line-autopilot/01_正解の一覧.md（B1・D9）と 03_場面と言い方の正誤表.md（CD29：「空きがなくなりました」は
本当に埋まったときだけ）。受け方は2つ（webhook の中でその場で処理する・受信箱から処理する）とも同じ答えになる。
言い方の読み取りそのもの（どの言い方を「はい」とみなすか）はここでは決めない。予約と返事が食い違わないことだけを見る。
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from sqlalchemy import update

from app.models.reservation import Reservation
from app.services import reservation_service
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import YES, _book, _day, _patient, _reservation, clinic, send
from tests.test_line_robust_real_db import Inbox, _all, _ask_cancel, _ask_change, _ask_new, _joined
from tests.test_same_slot_at_once_real_db import (
    SERVICE,
    _another_patient,
    _both_look_first,
    _doubled,
    _hours,
    _on_screen,
)

NO = {"intent": "other", "polarity": "negative", "has_reservation_intent": False}
ASKS = {"intent": "question", "polarity": "none", "has_reservation_intent": False}

# 点検では33の言い方を流した。ここには、時間のかかりすぎない代表だけを残す
WORDINGS = {
    "new": [
        ("はい", YES),
        ("はい、でも30分遅らせられますか", {"intent": "change", "polarity": "affirmative"}),
        ("まだ空いてますか？", ASKS),
    ],
    "change": [
        ("はい", YES),
        ("はい、もし空いてなければ13時のままで", {**YES, "time": "13:00"}),
        ("このままでいいです", NO),
    ],
    "cancel": [
        ("はい", YES),
        ("キャンセルしません", {"intent": "cancel", "polarity": "negative"}),
    ],
}
WANTED = {"new": "15:00", "change": "16:00", "cancel": "13:00"}  # スタッフが同時に入れる時刻


async def _start_over(sessions) -> None:
    """次の言い方のために、枠を全部空ける（診療所の用意は場面ごとに1回だけ）。"""
    async with sessions() as db:
        await db.execute(update(Reservation).values(status="CANCELLED"))
        await db.commit()


async def _one_after_the_other(first, second) -> tuple:
    """先の側が重なりを調べ終えて、まだ書いていない所で、次の側を始める（予約を書かない返事なら、終わってから）。

    秒数で決めると混んだ PC で順番が変わる。鍵が取られたかで決めると、鍵の無いコードで同時にならず、守りを確かめられない。
    """
    looked = asyncio.Event()
    original = reservation_service.check_conflict

    async def look(*args, **kwargs):
        found = await original(*args, **kwargs)
        looked.set()
        return found

    with patch(f"{SERVICE}.check_conflict", new=look), _both_look_first(SERVICE):
        ahead, signal = asyncio.create_task(first), asyncio.create_task(looked.wait())
        await asyncio.wait({ahead, signal}, return_when=asyncio.FIRST_COMPLETED)
        signal.cancel()
        return tuple(await asyncio.gather(ahead, second))


async def _answer_at_once(sessions, ids, box: Inbox, scene: str, wording: str, parse: dict, route: str, first: str) -> None:
    day = _day(9)
    uid, patient_id = await _patient(sessions)
    other = await _another_patient(sessions)
    own = None
    if scene == "new":
        await _book(sessions, None, ids["ueda"], day, WANTED[scene])  # 空いている担当を1人だけにする
        await _ask_new(box, uid, day)
    else:
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await (_ask_change(box, uid, own, day, "16:00") if scene == "change" else _ask_cancel(box, uid))

    already = len(box.delivered(uid))
    if route == "inbox":
        box.parses[wording] = parse
        await box.receive(box.event(uid, text=wording))
        by_line = box.work()
    else:
        by_line = send(sessions, uid, wording, parse)
    by_staff = _on_screen(sessions, other, ids["tokita"], day, WANTED[scene])
    if first == "line_first":
        sent, screen = await _one_after_the_other(by_line, by_staff)
    else:
        screen, sent = await _one_after_the_other(by_staff, by_line)
    if route == "inbox":
        sent = box.delivered(uid)[already:]
    told = _joined(sent)
    again = _joined(await (
        box.say(uid, wording, parse) if route == "inbox" else send(sessions, uid, wording, parse)
    ))
    mine = [r for r in await _all(sessions, patient_id) if r.status == "CONFIRMED"]
    kept = await _reservation(sessions, own) if own else None

    seen = (wording, screen, [_hours(r) for r in mine], told, again)
    assert await _doubled(sessions) == [], seen
    # 返事が無いまま止まらない。手続きが済んだあとの、もう一度の「はい」には返信しない（A03）
    assert told and (again or wording == "はい"), seen
    assert len(mine) <= 1, seen  # 同じ言い方をもう一度送っても、予約は増えない
    if scene == "cancel":
        assert ("ご予約をキャンセルしました" in told) == (kept.status == "CANCELLED"), seen
        assert parse.get("polarity") == "affirmative" or kept.status == "CONFIRMED", seen
        return
    done = ("ご予約を確定しました" if scene == "new" else "ご予約を変更しました") in told
    assert done == ([_hours(r) for r in mine] == [WANTED[scene]]), seen
    assert done == (screen == 409), seen  # 通るのはどちらか片方。どちらも通らないことも無い
    assert "空きがなくなりました" not in told or isinstance(screen, dict), seen  # 本当に埋まったときだけ（CD29）
    assert scene == "new" or kept.status == "CONFIRMED", seen  # 変更できなくても、元の予約は残る
    if wording == "はい":
        assert done == (first == "line_first"), seen  # 2つの順番を、どちらも本当に試せている


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["line_first", "screen_first"])
@pytest.mark.parametrize("route", ["in_webhook", "inbox"])
@pytest.mark.parametrize("scene", list(WORDINGS))
async def test_an_answer_and_a_screen_booking_at_once_never_disagree(scene, route, first):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        for wording, parse in WORDINGS[scene]:
            await _answer_at_once(sessions, ids, Inbox(sessions), scene, wording, parse, route, first)
            await _start_over(sessions)
