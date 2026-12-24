"""LINE自動予約：まれに起きる場面（二重の［はい］・再送・途中で止まる・送信の失敗・スタッフの操作との重なり）を、
本番と同じ受信箱（line_webhook_events → process_pending_line_events）と本物の PostgreSQL で固定する。

正解は docs/line-autopilot/01_正解の一覧.md（原則1・A11・B1・D8・D15・E1・H1・Q35・CD15）。
決まっていない所（おわびの回数・6件以上の一覧の一言など）は Claude Code が決めたこととして、各テストに書く。

見るのは、予約表（reservations）・患者に届いた通数・会話の状態・受信箱の記録。
LINE への送信と AI の読み取りだけを差し替える（返信トークンは1回しか使えない、も本物と同じにする）。
"""
from __future__ import annotations

import time as time_module
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.api import line
from app.models.line_webhook_event import LineWebhookEvent
from app.models.notification_log import NotificationLog
from app.models.reservation import Reservation
from app.services import line_inbox
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import (
    _BASE_PARSE,
    YES,
    _at,
    _book,
    _buttons,
    _day,
    _patient,
    _reservation,
    _set_state,
    _state,
    clinic,
)
from tests.test_line_shorten_real_db import _stop

ADMIN = "U-admin-for-test"
_APOLOGY = "申し訳ございません"  # 返せなかったときの文の、どの言い方にも入る所。ここで見るのは「何通出るか」


# ─── 受信箱を通す道具 ───


class Inbox:
    """LINE から届いた1通を受信箱に入れ、2秒ごとの処理と同じ関数で処理する。"""

    def __init__(self, sessions):
        self.sessions = sessions
        self.posts: list[dict] = []  # LINE へ送ろうとしたもの全部（失敗も）
        self.used_tokens: set[str] = set()
        self.alerted: dict = {}  # 管理者への知らせの重複を落とす記録（テストごとに空から）
        self.parses: dict[str, dict] = {"はい": YES}
        self.status = lambda kind, to: 200  # 送信の結果（テストで差し替える）
        self.on_parse = lambda *_args, **_kwargs: None  # 読み取りのときに呼ぶ（テストで差し替える）

    # 届いたもの
    def delivered(self, uid: str) -> list[dict]:
        return [m for post in self.posts if post["ok"] and post["to"] == uid for m in post["messages"]]

    def to_admin(self) -> list[dict]:
        return [m for post in self.posts if post["ok"] and post["to"] == ADMIN for m in post["messages"]]

    def text(self, uid: str) -> str:
        return "\n".join(str(m.get("text") or m.get("altText") or "") for m in self.delivered(uid))

    async def _post(self, _client, url, **kwargs):
        body = kwargs.get("json") or {}
        kind = "reply" if url.endswith("/reply") else "push"
        token = body.get("replyToken")
        to = self.token_owner.get(token) if kind == "reply" else body.get("to")
        status = self.status(kind, to)
        if kind == "reply" and token in self.used_tokens:
            status = 400  # LINE の返信トークンは1回しか使えない
        if kind == "reply" and status == 200:
            self.used_tokens.add(token)
        self.posts.append({"kind": kind, "to": to, "messages": body.get("messages") or [], "ok": status == 200})
        return type("Response", (), {"status_code": status, "text": "{}", "json": lambda _self: {}})()

    token_owner: dict[str, str] = {}

    def event(self, uid: str, *, text: str | None = None, data: str | None = None, at: float | None = None) -> dict:
        token = f"rt-{uuid4().hex}"
        self.token_owner = {**self.token_owner, token: uid}
        event = {
            "webhookEventId": f"ev-{uuid4().hex}",
            "replyToken": token,
            "timestamp": int((at or time_module.time()) * 1000),
            "source": {"userId": uid},
        }
        if data is not None:
            return {**event, "type": "postback", "postback": {"data": data}}
        return {**event, "type": "message", "message": {"type": "text", "text": text}}

    async def receive(self, *events: dict) -> int:
        async with self.sessions() as db:
            queued = await line.enqueue_line_events(db, list(events))
            await db.commit()
        return queued

    async def work(self, rounds: int = 1) -> None:
        async def fake_parse(message, *_args, **_kwargs):
            self.on_parse()
            return {**_BASE_PARSE, **self.parses.get(str(message).strip(), {})}

        with ExitStack() as stack:
            stack.enter_context(patch("app.api.line.async_session", self.sessions))
            stack.enter_context(patch("app.api.line.settings.line_autopilot_enabled", True))
            stack.enter_context(patch("app.api.line.settings.admin_line_developer_user_id", ADMIN))
            stack.enter_context(patch("app.api.line.settings.line_channel_developer_access_token", "test-admin-token"))
            stack.enter_context(patch("app.services.line_alerts._LAST_SOS_SENT", self.alerted))
            stack.enter_context(patch("app.services.line_reply.settings.line_channel_access_token", "test-token"))
            stack.enter_context(patch("app.services.line_reply.httpx.AsyncClient.post", new=self._post_method()))
            stack.enter_context(patch("app.api.line._get_line_display_name", new=AsyncMock(return_value="記録 太郎")))
            stack.enter_context(patch("app.api.line.parse_line_message", new=fake_parse))
            for _ in range(rounds):
                await line.process_pending_line_events()

    def _post_method(self):
        async def fake_post(client, url, **kwargs):
            return await self._post(client, url, **kwargs)

        return fake_post

    async def say(self, uid: str, text: str, parse: dict | None = None) -> list[dict]:
        if parse is not None:
            self.parses[text] = parse
        before = len(self.delivered(uid))
        await self.receive(self.event(uid, text=text))
        await self.work()
        return self.delivered(uid)[before:]

    async def tap(self, uid: str, data: str) -> list[dict]:
        before = len(self.delivered(uid))
        await self.receive(self.event(uid, data=data))
        await self.work()
        return self.delivered(uid)[before:]


def _data(sent: list[dict], label: str) -> str:
    for button in _buttons(sent):
        if button.get("label") == label:
            return button["data"]
    raise AssertionError(f"ボタン「{label}」が無い: {[b.get('label') for b in _buttons(sent)]}")


def _joined(sent: list[dict]) -> str:
    return "\n".join(str(m.get("text") or "") for m in sent)


def _stamp(day, hhmm: str) -> str:
    return _at(day, hhmm).strftime("%Y/%m/%d %H:%M")


async def _all(sessions, patient_id: int | None = None) -> list[Reservation]:
    async with sessions() as db:
        query = select(Reservation).order_by(Reservation.start_time)
        if patient_id is not None:
            query = query.where(Reservation.patient_id == patient_id)
        return list((await db.execute(query)).scalars().all())


async def _confirmed(sessions, patient_id: int) -> list[str]:
    return [
        r.start_time.astimezone(JST).strftime("%m-%d %H:%M")
        for r in await _all(sessions, patient_id)
        if r.status == "CONFIRMED"
    ]


async def _notices(sessions, event_type: str) -> int:
    async with sessions() as db:
        return await db.scalar(
            select(func.count()).select_from(NotificationLog).where(NotificationLog.event_type == event_type)
        )


async def _records(sessions) -> list[LineWebhookEvent]:
    async with sessions() as db:
        return list((await db.execute(select(LineWebhookEvent).order_by(LineWebhookEvent.id))).scalars().all())


async def _ask_new(box: Inbox, uid: str, day, hhmm: str = "15:00") -> list[dict]:
    """新しい予約の確認（はい／いいえ）まで進める。"""
    hour = int(hhmm[:2])
    sent = await box.say(
        uid, f"{day.month}/{day.day}の{hour}時から予約したいです",
        {"intent": "new", "date": day.isoformat(), "time": hhmm},
    )
    assert (await _state(box.sessions, uid))["mode"] == "autopilot_booking_confirm", _joined(sent)
    return sent


async def _ask_cancel(box: Inbox, uid: str) -> list[dict]:
    """予約が1件の人の、取消の確認（はい／いいえ）まで進める。"""
    sent = await box.say(uid, "予約をキャンセルしたいです", {"intent": "cancel"})
    assert (await _state(box.sessions, uid))["mode"] == "autopilot_cancel_confirm", _joined(sent)
    return sent


async def _ask_change(box: Inbox, uid: str, reservation_id: int, day, hhmm: str) -> list[dict]:
    """変更の確認（はい／いいえ）まで進める。"""
    await _set_state(box.sessions, uid, "autopilot_change_datetime", {"autopilot_change_reservation_id": reservation_id})
    sent = await box.say(
        uid, f"{day.month}/{day.day}の{int(hhmm[:2])}時からに変えられますか？",
        {"intent": "change", "date": day.isoformat(), "time": hhmm},
    )
    assert (await _state(box.sessions, uid))["mode"] == "autopilot_change_confirm", _joined(sent)
    return sent


# ─── a：同じ［はい］を2回・同じ受信の再送（Q35・D8・H1） ───


@pytest.mark.asyncio
async def test_pressing_yes_twice_books_once_and_says_it_is_already_booked():
    """新しい予約の［はい］を2回：予約は1件。2回目は、済んだ旨（確定済み）と今の予約の日時（Q35）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        yes = _data(await _ask_new(box, uid, day), "はい")
        await box.tap(uid, yes)
        second = await box.tap(uid, yes)
        booked = await _confirmed(sessions, patient_id)

    assert booked == [f"{day:%m-%d} 15:00"]
    assert len(second) == 1
    text = _joined(second)
    assert "確定済み" in text and _stamp(day, "15:00") in text, text


@pytest.mark.asyncio
async def test_pressing_yes_twice_changes_once_and_says_it_is_already_changed():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        yes = _data(await _ask_change(box, uid, own, day, "16:00"), "はい")
        await box.tap(uid, yes)
        second = await box.tap(uid, yes)
        moved = await _reservation(sessions, own)
        changed = await _notices(sessions, "reservation_changed")

    assert moved.start_time == _at(day, "16:00")
    assert (moved.notes or "").count("予約変更") == 1 and changed == 1, moved.notes
    text = _joined(second)
    assert "変更済み" in text and _stamp(day, "16:00") in text, text


@pytest.mark.asyncio
async def test_pressing_yes_twice_cancels_once_and_the_other_reservation_stays():
    """予約が2件ある人が1件を取り消し、同じ［はい］をもう一度押す：残りの予約は取り消さない。取消済みの旨と、今の予約の日時（Q35）。"""
    async with clinic() as (sessions, ids):
        day, other = sorted((_day(9), _day(12)))
        uid, patient_id = await _patient(sessions)
        first = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        rest = await _book(sessions, patient_id, ids["tokita"], other, "15:00")
        box = Inbox(sessions)
        asked = await box.tap(uid, f"action=cancel_select&reservation_id={first}")
        yes = _data(asked, "はい")
        await box.tap(uid, yes)
        second = await box.tap(uid, yes)
        statuses = [(await _reservation(sessions, rid)).status for rid in (first, rest)]
        cancelled = await _notices(sessions, "reservation_cancelled")

    assert statuses == ["CANCELLED", "CONFIRMED"]
    assert cancelled == 1
    text = _joined(second)
    assert "キャンセル済み" in text and _stamp(day, "13:00") in text, text
    assert _stamp(other, "15:00") in text, f"残っている予約の日時が無い: {text}"


@pytest.mark.asyncio
async def test_an_old_yes_after_no_does_not_claim_it_was_booked():
    """［いいえ］で終えたあとに［はい］が押された：予約は作らない。予約が無いのに「確定済み」と言わない（B1）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        asked = await _ask_new(box, uid, day)
        await box.tap(uid, _data(asked, "いいえ"))
        late = await box.tap(uid, _data(asked, "はい"))
        booked = await _confirmed(sessions, patient_id)

    assert booked == []
    text = _joined(late)
    assert late and "確定済み" not in text and "終了" in text, text


async def _ask_both(box: Inbox, uid: str) -> list[dict]:
    await box.say(uid, "予約をキャンセルしたいです", {"intent": "cancel"})
    sent = await box.say(uid, "両方です", {"intent": "cancel"})
    assert (await _state(box.sessions, uid))["mode"] == "autopilot_cancel_confirm", _joined(sent)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["button", "words", "old_button_later"])
async def test_a_double_yes_while_cancelling_both_cancels_and_reports_once(how):
    """「両方」の取消は1回の確認にまとめ、［はい］で2件とも取り消す（オーナーの判断 Q04・CD62。以前は1件ずつ確認していた）。
    ［はい］が2回届いても、取り消すのも伝えるのも1回（Q35）。"""
    async with clinic() as (sessions, ids):
        day, other = sorted((_day(9), _day(12)))
        uid, patient_id = await _patient(sessions)
        first = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        rest = await _book(sessions, patient_id, ids["tokita"], other, "15:00")
        box = Inbox(sessions)
        asked = await _ask_both(box, uid)
        yes = _data(asked, "はい")
        if how == "button":
            await box.receive(box.event(uid, data=yes), box.event(uid, data=yes))
            await box.work(rounds=2)
        elif how == "words":
            await box.receive(box.event(uid, text="はい"), box.event(uid, text="はい"))
            await box.work(rounds=2)
        else:
            await box.tap(uid, yes)
            await box.tap(uid, yes)
        after = [(await _reservation(sessions, rid)).status for rid in (first, rest)]
        told = box.text(uid)
        notices = await _notices(sessions, "reservation_cancelled")

    assert _stamp(day, "13:00") in _joined(asked) and _stamp(other, "15:00") in _joined(asked), _joined(asked)
    assert after == ["CANCELLED", "CANCELLED"], told
    assert told.count("キャンセルしました") == 1, told
    assert notices == 2


@pytest.mark.asyncio
async def test_the_same_event_redelivered_after_a_restart_is_handled_once():
    """同じ受信（event_id）が、処理のあと・プロセスの起動し直しのあとにもう一度届いても、予約は1件・返事は1通。"""
    from app.services import line_debounce

    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        yes = box.event(uid, data=_data(await _ask_new(box, uid, day), "はい"))
        assert await box.receive(yes) == 1
        await box.work()
        before = len(box.delivered(uid))
        line_debounce.clear_debounce(uid)  # メモリの中の記録は、起動し直すと消える
        again = await box.receive({**yes, "deliveryContext": {"isRedelivery": True}})
        await box.work(rounds=2)
        booked = await _confirmed(sessions, patient_id)

    assert again == 0
    assert booked == [f"{day:%m-%d} 15:00"]
    assert len(box.delivered(uid)) == before


# ─── b：途中で止まって再試行される ───


def _fail_times(times: int, where: str = "app.api.line.mark_event_done"):
    """最初の times 回だけ、その場所で例外にする（そのあとは本物を呼ぶ）。"""
    module, name = where.rsplit(".", 1)
    real = getattr(__import__(module, fromlist=[name]), name)
    count = {"n": 0}

    async def flaky(*args, **kwargs):
        count["n"] += 1
        if count["n"] <= times:
            raise RuntimeError("テストで止める")
        return await real(*args, **kwargs)

    return patch(where, new=flaky)


@pytest.mark.asyncio
async def test_a_crash_before_the_reply_is_retried_silently_and_booked_once():
    """返事を作る所で1回止まり、再試行で通った：予約は1件・届く返事は確定の1通だけ。
    途中のおわび（担当者から…）は出さない。再試行で済むのに「できなかった」と伝えると、食い違う2通になる
    （Claude Code が決めたこと：おわびと管理者への通知は、再試行を使い切ったときに1回だけ）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        yes = _data(await _ask_new(box, uid, day), "はい")
        before = len(box.delivered(uid))
        await box.receive(box.event(uid, data=yes))
        with _fail_times(1, "app.api.line.update_request"):
            await box.work(rounds=3)
        sent = box.delivered(uid)[before:]
        booked = await _confirmed(sessions, patient_id)
        state = await _state(sessions, uid)

    assert booked == [f"{day:%m-%d} 15:00"]
    assert len(sent) == 1 and _APOLOGY not in _joined(sent), _joined(sent)
    assert box.to_admin() == []
    assert state["mode"] == "idle"


@pytest.mark.asyncio
async def test_when_every_retry_fails_the_apology_and_the_alert_go_out_once():
    """ずっと止まり続ける1通：患者へのおわびは1通、管理者への通知も1通。受信箱には failed で残る。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        await _ask_new(box, uid, day)
        before = len(box.delivered(uid))
        await box.receive(box.event(uid, text="はい"))
        with patch("app.api.line.get_request", new=AsyncMock(side_effect=RuntimeError("テストで止める"))):
            await box.work(rounds=line_inbox.MAX_ATTEMPTS + 2)
        sent = box.delivered(uid)[before:]
        records = await _records(sessions)
        booked = await _confirmed(sessions, patient_id)

    assert [_APOLOGY in _joined([m]) for m in sent] == [True], _joined(sent)
    assert len(box.to_admin()) == 1
    assert records[-1].status == "failed" and records[-1].attempts == line_inbox.MAX_ATTEMPTS
    assert booked == []


@pytest.mark.asyncio
async def test_a_retry_after_the_start_has_passed_still_reports_the_booking_that_was_made():
    """予約を作った直後に止まり、再試行のときには開始が過ぎている：作った予約の確定を伝える。別の枠を案内し直さない。"""
    from tests.test_line_time_date_real_db import _received_at

    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        yes = _data(await _ask_new(box, uid, day), "はい")
        before = len(box.delivered(uid))
        await box.receive(box.event(uid, data=yes))
        with _fail_times(1, "app.api.line.update_request"):
            await box.work()
        assert await _confirmed(sessions, patient_id) == [f"{day:%m-%d} 15:00"]
        async with sessions() as db:  # 会話の「その日のうちだけ」（Q43）に当たらないよう、最後の動きをその日に合わせる
            await _touch(db, uid, _at(day, "14:59"))
        with _received_at(_at(day, "15:01")):
            await box.work()
        sent = box.delivered(uid)[before:]
        booked = await _confirmed(sessions, patient_id)

    assert booked == [f"{day:%m-%d} 15:00"]
    assert len(sent) == 1 and "15:00" in _joined(sent) and "確定" in _joined(sent), _joined(sent)
    assert "承れません" not in _joined(sent)


async def _touch(db, uid: str, moment) -> None:
    from app.models.line_user_state import LineUserState

    row = (await db.execute(select(LineUserState).where(LineUserState.line_user_id == uid))).scalar_one()
    row.context_data = {**(row.context_data or {}), "last_activity_at": moment.isoformat()}
    await db.commit()


@pytest.mark.asyncio
async def test_a_crash_in_the_middle_of_a_change_moves_and_records_it_once():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        yes = _data(await _ask_change(box, uid, own, day, "16:00"), "はい")
        # 時刻に加えてメニューも変える確認にする
        await _set_state(sessions, uid, "autopilot_change_confirm", {
            "autopilot_change_menu_kind": "self_pay", "autopilot_change_menu_id": menus["muscle"],
            "autopilot_change_menu_name": "マッスルセラピー",
        })
        before = len(box.delivered(uid))
        await box.receive(box.event(uid, data=yes))
        with _fail_times(1, "app.api.line.remember_completed_booking"):
            await box.work(rounds=2)
        sent = box.delivered(uid)[before:]
        moved = await _reservation(sessions, own)
        changed = await _notices(sessions, "reservation_changed")

    assert moved.start_time == _at(day, "16:00") and moved.menu_id == menus["muscle"]
    assert (moved.notes or "").count("から予約変更") == 1, moved.notes
    assert (moved.notes or "").count("メニューを") == 1, moved.notes
    assert changed == 2, "時刻とメニューで1回ずつ"
    assert len(sent) == 1 and "16:00" in _joined(sent), _joined(sent)


@pytest.mark.asyncio
async def test_a_crash_in_the_middle_of_a_cancel_cancels_once_and_replies_once():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        yes = _data(await _ask_cancel(box, uid), "はい")
        before = len(box.delivered(uid))
        await box.receive(box.event(uid, data=yes))
        with _fail_times(1, "app.api.line.reset_autopilot_failures"):
            await box.work(rounds=2)
        sent = box.delivered(uid)[before:]
        after = await _reservation(sessions, own)
        cancelled = await _notices(sessions, "reservation_cancelled")

    assert after.status == "CANCELLED"
    assert cancelled == 1
    assert len(sent) == 1 and "キャンセル" in _joined(sent) and _APOLOGY not in _joined(sent), _joined(sent)


# ─── d：確認を出したあとに、スタッフが予約表を動かした（D15・原則1・Q35） ───


async def _offered(sessions, uid: str) -> list[dict]:
    draft = (await _state(sessions, uid))["draft"]
    return (draft.get("autopilot_offer") or {}).get("candidates") or []


async def _fill(sessions, ids, how: str, day, hhmm: str) -> None:
    """スタッフが、その時刻の2人の担当を埋める（電話の予約／止めの枠）。"""
    for practitioner_id in (ids["tokita"], ids["ueda"]):
        if how == "phone":
            await _book(sessions, None, practitioner_id, day, hhmm)
        else:
            await _stop(sessions, practitioner_id, day, hhmm, f"{int(hhmm[:2]) + 1:02d}:{hhmm[3:]}", "枠オサエ")


async def _pick_from_offer(box: Inbox, uid: str, day) -> tuple[list[dict], str]:
    """候補を出させて、1つ目のボタンを選び、選んだ枠の確認（はい／いいえ）まで進める。"""
    offer = await box.say(
        uid, f"{day.month}/{day.day}の午後で予約したいです",
        {"intent": "new", "date": day.isoformat(), "constraints": ["time_range:afternoon"]},
    )
    first = [b for b in _buttons(offer) if b.get("data")][0]
    sent = await box.tap(uid, first["data"])
    state = await _state(box.sessions, uid)
    assert state["mode"] == "autopilot_slot_confirm", _joined(sent)
    return sent, state["draft"]["autopilot_picked_slot"]["start"]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["phone", "stop"])
@pytest.mark.parametrize("route", ["asked_time", "picked_slot"])
async def test_a_slot_filled_by_the_staff_before_yes_is_not_booked_and_near_slots_are_offered(route, how):
    """確認を出したあとに、電話の予約・止めの枠がその時刻に入った：［はい］でも予約は作らず、近い空きをボタンで出す（原則1・D15）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        if route == "asked_time":
            asked, wanted = await _ask_new(box, uid, day), "15:00"
        else:
            asked, wanted = await _pick_from_offer(box, uid, day)
        await _fill(sessions, ids, how, day, wanted)
        sent = await box.tap(uid, _data(asked, "はい"))
        booked = await _confirmed(sessions, patient_id)
        offered = await _offered(sessions, uid)
        choices = [b for b in _buttons(sent) if b.get("data")]
        assert booked == [], _joined(sent)
        assert offered and len(choices) == len(offered), _joined(sent)
        assert all(slot["start"] != wanted for slot in offered), offered
        assert {slot["date"] for slot in offered} == {day.isoformat()}
        # 出した近い枠から、そのまま予約まで進める
        again = await box.tap(uid, choices[0]["data"])
        await box.tap(uid, _data(again, "はい"))
        booked = await _confirmed(sessions, patient_id)

    assert booked == [f"{day:%m-%d} {offered[0]['start']}"]


@pytest.mark.asyncio
async def test_a_reservation_the_staff_made_for_the_same_patient_is_told_with_slots_beside_it():
    """確認を出したあとに、電話で同じ患者の同じ時刻の予約が別の担当で入った：もう1件は作らず、今のご予約を伝える。
    以前は伝えて会話を終えていたが、重ならない候補と、ご予約の変更の道も添える（Claude Code が決めたこと 2026-12-23。
    根拠は D14・CD29・Q14・Q20）。担当まで同じ予約が入ったときは、今までどおり伝えて終える
    （test_line_own_booking_and_done_facts_real_db.py）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        asked = await _ask_new(box, uid, day)
        await _book(sessions, patient_id, ids["ueda"], day, "15:00")
        sent = await box.tap(uid, _data(asked, "はい"))
        booked = await _confirmed(sessions, patient_id)
        state = await _state(sessions, uid)

    text = _joined(sent)
    assert booked == [f"{day:%m-%d} 15:00"]
    assert f"{day.month}/{day.day}(" in text and "15:00〜16:00（担当: 見本 上田）にご自身のご予約" in text, text
    assert "お取りしておりません" in text and "予約を変更したい" in text, text
    assert _buttons(sent) and state["mode"] == "adjusting", text
    assert all(b["data"] for b in _buttons(sent)), text


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["phone", "stop"])
async def test_a_change_target_filled_by_the_staff_before_yes_keeps_the_reservation_and_offers_near_slots(how):
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "11:00")
        box = Inbox(sessions)
        asked = await _ask_change(box, uid, own, day, "16:00")
        await _fill(sessions, ids, how, day, "16:00")
        sent = await box.tap(uid, _data(asked, "はい"))
        kept = await _reservation(sessions, own)
        offered = await _offered(sessions, uid)
        choices = [b for b in _buttons(sent) if b.get("data")]
        assert kept.start_time == _at(day, "11:00")
        assert offered and len(choices) == len(offered), _joined(sent)
        assert all(slot["start"] != "16:00" for slot in offered), offered
        again = await box.tap(uid, choices[0]["data"])
        await box.tap(uid, _data(again, "はい"))
        moved = await _reservation(sessions, own)

    assert moved.start_time == _at(day, offered[0]["start"])


async def _staff_cancels(sessions, reservation_id: int) -> None:
    async with sessions() as db:
        (await db.get(Reservation, reservation_id)).status = "CANCELLED"
        await db.commit()


async def _staff_moves(sessions, reservation_id: int, day, hhmm: str) -> None:
    async with sessions() as db:
        reservation = await db.get(Reservation, reservation_id)
        length = reservation.end_time - reservation.start_time
        reservation.start_time = _at(day, hhmm)
        reservation.end_time = _at(day, hhmm) + length
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("asking", ["move", "keep"])
async def test_a_reservation_cancelled_by_the_staff_during_the_change_is_not_revived(asking):
    """変更の確認の最中に、スタッフがその予約を取り消した：動かさず、取り消されていることと今のご予約を伝える。
    「ご予約はこのままで承っております」とも言わない（B1・Q35）。"""
    async with clinic() as (sessions, ids):
        day, other = sorted((_day(9), _day(12)))
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _book(sessions, patient_id, ids["tokita"], other, "15:00")
        box = Inbox(sessions)
        asked = await _ask_change(box, uid, own, day, "16:00" if asking == "move" else "13:00")
        await _staff_cancels(sessions, own)
        sent = await box.tap(uid, _data(asked, "はい"))
        after = await _reservation(sessions, own)
        state = await _state(sessions, uid)

    assert after.status == "CANCELLED" and after.start_time == _at(day, "13:00")
    text = _joined(sent)
    assert _stamp(day, "13:00") in text and "キャンセル" in text, text
    assert _stamp(other, "15:00") in text, f"今のご予約が無い: {text}"
    assert "このまま" not in text and state["mode"] == "idle"


@pytest.mark.asyncio
async def test_a_reservation_moved_by_the_staff_during_the_change_is_asked_again_with_the_current_time():
    """変更の確認の最中に、スタッフがその予約を別の時刻へ動かした：黙って上書きせず、今の日時を伝えて確認し直す。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        asked = await _ask_change(box, uid, own, day, "16:00")
        await _staff_moves(sessions, own, day, "14:00")
        sent = await box.tap(uid, _data(asked, "はい"))
        middle = await _reservation(sessions, own)
        assert middle.start_time == _at(day, "14:00"), _joined(sent)
        text = _joined(sent)
        assert "14:00" in text and "16:00" in text, text
        await box.tap(uid, _data(sent, "はい"))
        moved = await _reservation(sessions, own)

    assert moved.start_time == _at(day, "16:00")


@pytest.mark.asyncio
async def test_a_reservation_moved_by_the_staff_during_the_cancel_is_asked_again_with_the_current_time():
    """取消の確認の最中に、スタッフがその予約を動かした：見ていない日時の予約を取り消さない。今の日時で確認し直す。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        asked = await _ask_cancel(box, uid)
        await _staff_moves(sessions, own, day, "17:00")
        sent = await box.tap(uid, _data(asked, "はい"))
        middle = await _reservation(sessions, own)
        assert middle.status == "CONFIRMED", _joined(sent)
        assert _stamp(day, "17:00") in _joined(sent), _joined(sent)
        await box.tap(uid, _data(sent, "はい"))
        after = await _reservation(sessions, own)

    assert after.status == "CANCELLED"


@pytest.mark.asyncio
async def test_a_reservation_already_cancelled_by_the_staff_is_reported_as_cancelled():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        asked = await _ask_cancel(box, uid)
        await _staff_cancels(sessions, own)
        sent = await box.tap(uid, _data(asked, "はい"))
        after = await _reservation(sessions, own)
        state = await _state(sessions, uid)

    assert after.status == "CANCELLED" and state["mode"] == "idle"
    assert len(sent) == 1 and "キャンセル" in _joined(sent) and _APOLOGY not in _joined(sent)


# ─── e：予約が6件以上ある人の一覧 ───


async def _seven(sessions, ids, patient_id: int) -> list:
    """遠い日から順に登録する（並びが登録の順でないことも確かめる）。"""
    days = sorted({_day(offset) for offset in range(3, 40, 2)})[:7]
    for day in reversed(days):
        await _book(sessions, patient_id, ids["tokita"], day, "13:00")
    return days


@pytest.mark.asyncio
@pytest.mark.parametrize("wish", ["cancel", "change"])
async def test_a_list_of_more_than_five_reservations_says_there_are_more(wish):
    """予約が7件：近い順に5件を出し、ほかにもご予約があることと電話の案内を一言（Claude Code が決めたこと）。"""
    words = {"cancel": "予約をキャンセルしたいです", "change": "予約を変更したいです"}[wish]
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        days = await _seven(sessions, ids, patient_id)
        box = Inbox(sessions)
        sent = await box.say(uid, words, {"intent": wish})
        listed = _joined(sent)
        again = await box.say(uid, "これです", {"intent": "other"})

    for text in (listed, _joined(again)):
        numbered = [row for row in text.splitlines() if row[:2] in {f"{n}." for n in range(1, 10)}]
        assert [f"{d.month}/{d.day}" in row for d, row in zip(days[:5], numbered)] == [True] * 5, text
        assert len(numbered) == 5
        assert "ほかにもご予約がございます" in text and "お電話" in text, text
    assert len(_buttons(sent)) == len(_buttons(again)) == 3


@pytest.mark.asyncio
async def test_a_reservation_beyond_the_list_can_be_cancelled_by_its_date():
    """一覧に出ていない7件目も、日付を言えば、その予約の取消の確認へ進む（別の予約を取り消さない）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        days = await _seven(sessions, ids, patient_id)
        last = days[-1]
        box = Inbox(sessions)
        await box.say(uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        words = f"{last.month}/{last.day}の予約です"
        sent = await box.say(uid, words, {"intent": "cancel", "date": last.isoformat()})
        assert _stamp(last, "13:00") in _joined(sent), _joined(sent)
        await box.tap(uid, _data(sent, "はい"))
        left = await _confirmed(sessions, patient_id)

    assert left == [f"{d:%m-%d} 13:00" for d in days[:-1]]


@pytest.mark.asyncio
async def test_five_reservations_are_listed_without_the_extra_words():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        for day in sorted({_day(offset) for offset in range(3, 40, 2)})[:5]:
            await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        sent = await Inbox(sessions).say(uid, "予約をキャンセルしたいです", {"intent": "cancel"})

    assert "ほかにも" not in _joined(sent)


# ─── g：予約と取消を何十回も繰り返す ───


@pytest.mark.asyncio
async def test_thirty_rounds_of_booking_and_cancelling_leave_nothing_behind():
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        for _round in range(30):
            booked = await box.tap(uid, _data(await _ask_new(box, uid, day), "はい"))
            assert await _confirmed(sessions, patient_id) == [f"{day:%m-%d} 15:00"], _joined(booked)
            await box.tap(uid, _data(await _ask_cancel(box, uid), "はい"))
            assert await _confirmed(sessions, patient_id) == []
        rows = await _all(sessions, patient_id)
        records = await _records(sessions)
        made, cancelled = await _notices(sessions, "new_reservation"), await _notices(sessions, "reservation_cancelled")
        state = await _state(sessions, uid)

    assert [r.status for r in rows] == ["CANCELLED"] * 30, "仮押さえ・残った予約が無い"
    assert (made, cancelled) == (30, 30)
    assert {r.status for r in records} == {"done"} and all(r.attempts == 1 for r in records)
    assert state["mode"] == "idle" and box.to_admin() == []


# ─── h：ほぼ同時の2通 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("arrival", ["in_order", "reversed"])
async def test_two_messages_at_almost_the_same_time_are_read_in_the_order_they_were_sent(arrival):
    """「◯/◯に予約したい」「15時で」がほぼ同時に届く（受信箱に入る順が逆でも）：送った順に処理し、1つの予約の話になる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        first_words, second_words = f"{day.month}/{day.day}に予約したいです", "15時で"
        box.parses[first_words] = {"intent": "new", "date": day.isoformat()}
        box.parses[second_words] = {"intent": "new", "time": "15:00"}
        # 返事の前に続けて届いた文は、1つの文にまとめて読む（B5）
        box.parses[f"{first_words}\n{second_words}"] = {"intent": "new", "date": day.isoformat(), "time": "15:00"}
        now = time_module.time()
        first = box.event(uid, text=first_words, at=now)
        second = box.event(uid, text=second_words, at=now + 0.2)
        await box.receive(*((first, second) if arrival == "in_order" else (second, first)))
        await box.work(rounds=3)
        state = await _state(sessions, uid)
        records = await _records(sessions)
        last = [m for m in box.delivered(uid) if m.get("quickReply")][-1:]
        assert state["draft"].get("time") == "15:00", box.text(uid)
        if state["mode"] == "adjusting":  # 候補の1つ目＝言った時刻を選ぶ
            last = await box.tap(uid, [b for b in _buttons(last) if b.get("data")][0]["data"])
        await box.tap(uid, _data(last, "はい"))
        booked = await _confirmed(sessions, patient_id)

    assert [(r.status, r.attempts) for r in records] == [("done", 1), ("done", 1)]
    assert booked == [f"{day:%m-%d} 15:00"]


@pytest.mark.asyncio
async def test_two_yes_words_at_almost_the_same_time_book_once():
    """文字の「はい」が2通、ほぼ同時に届く：予約は1件。2通目で新しい手続きを始めない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        await _ask_new(box, uid, day)
        before = len(box.delivered(uid))
        await box.receive(box.event(uid, text="はい"), box.event(uid, text="はい"))
        await box.work(rounds=2)
        booked = await _confirmed(sessions, patient_id)
        sent = box.delivered(uid)[before:]

    assert booked == [f"{day:%m-%d} 15:00"]
    assert sum("確定" in _joined([m]) for m in sent) >= 1


# ─── j：LINE への送信が失敗した ───


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500])
async def test_a_reply_that_never_reaches_the_patient_is_recorded_and_told_once(status):
    """予約は動いたのに、返信も push も失敗した：予約は1件のまま（やり直して二重にしない）。
    画面の通知に「返事が届いていない」を1件残し、管理者へも1回だけ知らせる（Claude Code が決めたこと）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        yes = _data(await _ask_new(box, uid, day), "はい")
        before = len(box.delivered(uid))
        box.status = lambda kind, to: 200 if to == ADMIN else status
        await box.receive(box.event(uid, data=yes))
        await box.work(rounds=3)
        booked = await _confirmed(sessions, patient_id)
        records = await _records(sessions)
        told = await _undelivered_notices(sessions)

    assert booked == [f"{day:%m-%d} 15:00"]
    assert box.delivered(uid)[before:] == []
    assert (records[-1].status, records[-1].attempts) == ("done", 1)
    assert len(told) == 1 and str(patient_id) in told[0], told
    assert "記録 太郎" not in told[0] and uid not in told[0]
    assert len(box.to_admin()) == 1
    assert uid not in _joined(box.to_admin()) and "記録" not in _joined(box.to_admin())


async def _undelivered_notices(sessions) -> list[str]:
    async with sessions() as db:
        rows = (
            await db.execute(select(NotificationLog).where(NotificationLog.event_type == "line_manual_mode"))
        ).scalars().all()
    return [row.message for row in rows if "届いていません" in row.message]


@pytest.mark.asyncio
async def test_a_failed_reply_that_the_push_delivers_is_not_reported():
    """返信が失敗しても push で届いたら、知らせは要らない。同じ文は1通だけ。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        yes = _data(await _ask_new(box, uid, day), "はい")
        before = len(box.delivered(uid))
        box.status = lambda kind, to: 500 if kind == "reply" else 200
        await box.receive(box.event(uid, data=yes))
        await box.work(rounds=2)
        told = await _undelivered_notices(sessions)

    assert len(box.delivered(uid)[before:]) == 1
    assert told == [] and box.to_admin() == []


# ─── c：受信の時刻が起点（A11・E1） ───


@contextmanager
def _clock(moment):
    """サーバーの時計（datetime.now）を moment にする。now_jst() は本物のまま動かす。"""
    from app.utils import datetime_jst

    real = datetime_jst.datetime

    class Frozen(real):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

    with patch.object(datetime_jst, "datetime", Frozen):
        yield


@pytest.mark.asyncio
async def test_today_is_the_day_the_message_was_received_even_if_it_is_handled_after_midnight():
    """23:59:30 に届いた「明日の15時」を 0:00:10 に処理する：届いた日の翌日（E1）。"""
    async with clinic() as (sessions, ids):
        received_day, asked_day = _day(20), None
        asked_day = received_day + timedelta(days=1)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        received = _at(received_day, "23:59") + timedelta(seconds=30)
        seen = []

        def note_today(*_args, **_kwargs):
            seen.append(line.now_jst().date())

        box.on_parse = note_today
        await box.receive(box.event(uid, text="明日の15時に予約したいです", at=received.timestamp()))
        with _clock(received + timedelta(seconds=40)):
            await box.work()
            after = line.now_jst()

    assert seen and set(seen) == {received_day}
    assert after == received + timedelta(seconds=40), "1通の処理が終われば、時計どおりに戻る"
    assert asked_day


@pytest.mark.asyncio
async def test_the_fifteen_minutes_are_counted_from_when_the_message_was_received():
    """10:14:50 に届いた「10:30」を 10:16:10 に処理する：受けてから15分後（10:29:50）以降なので受けられる（A11）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        words = "今日の10時30分に予約したいです"
        box.parses[words] = {"intent": "new", "date": day.isoformat(), "time": "10:30"}
        received = _at(day, "10:14") + timedelta(seconds=50)
        await box.receive(box.event(uid, text=words, at=received.timestamp()))
        with _clock(received + timedelta(seconds=80)):
            await box.work()
            sent = box.delivered(uid)
            assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _joined(sent)
            await box.receive(box.event(uid, data=_data(sent, "はい"), at=(received + timedelta(seconds=80)).timestamp()))
            await box.work()
        booked = await _confirmed(sessions, patient_id)

    assert booked == [f"{day:%m-%d} 10:30"]


@pytest.mark.asyncio
async def test_a_message_handled_much_later_uses_the_clock_not_the_old_time():
    """止まっていて1時間あとに処理する：届いた時刻で数えると、もう過ぎた枠を案内してしまう。時計どおりに数える（Claude Code が決めたこと）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        box = Inbox(sessions)
        words = "今日の10時30分に予約したいです"
        box.parses[words] = {"intent": "new", "date": day.isoformat(), "time": "10:30"}
        received = _at(day, "10:10")
        await box.receive(box.event(uid, text=words, at=received.timestamp()))
        with _clock(received + timedelta(hours=1)):
            await box.work()
            offered = await _offered(sessions, uid)
        sent = box.delivered(uid)

    assert sent
    assert all(slot["start"] >= "11:25" for slot in offered), offered
    assert "10:30〜は空いております" not in _joined(sent)
