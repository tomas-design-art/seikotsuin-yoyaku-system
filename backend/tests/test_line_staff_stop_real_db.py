"""LINE自動予約：スタッフが患者さんごとに自動の返事を止める（A12・CD65）。本物の PostgreSQL で固定する。

オーナーの判断 2026-12-23（docs/line-autopilot/01_正解の一覧.md の A12・A8、03 の CD65・CD67）：
  - 止めた人には A8 と同じく何もしない（返信・AI・記録・通知なし）。古いボタン・合言葉にも何もしない
  - 止めたとき、途中の下書き・確認は捨てる。動かしたあとに古い確認は生き返らない
  - もう一度動かすのもスタッフ。患者さんが自分で動かし直すことはできない
  - 止めは患者さんに付く。別の LINE から同じ人として登録しようとしても、つながず医院への電話を案内する

受け口は /webhook から通す（webhook の中で処理する受け方＝legacy と、受信箱に入れる受け方＝autopilot・all）。
"""
from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack, asynccontextmanager
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.api import line
from app.api.auth import _create_token
from app.database import get_db
from app.main import app
from app.models.audit_log import AuditLog
from app.models.line_autopilot_log import LineAutopilotLog
from app.models.line_user_state import LineUserState
from app.models.line_webhook_event import LineWebhookEvent
from app.models.notification_log import NotificationLog
from app.models.patient import Patient
from app.models.reservation import Reservation
from app.services import autopilot_log, line_state
from tests.test_line_change_cancel_real_db import _BASE_PARSE, YES, _buttons, _day, _patient, _set_state, clinic

# 実在しない氏名・電話・生年月日（見本）
NAME, READING, PHONE, BIRTH = "見本 花子", "みほん はなこ", "09000000000", date(1990, 4, 1)
OPERATOR = "見本 受付"

STOP, RESUME = "line-autopilot-stop", "line-autopilot-resume"


# ─── スタッフの画面から押す ───


@asynccontextmanager
async def staff_screen(sessions, *, logged_in: bool = True):
    """患者さんの画面と同じ口（/api/patients）を、使い捨ての院に向けて呼ぶ。"""

    async def _db():
        async with sessions() as db:
            yield db

    headers = {"X-Operator": quote(OPERATOR)}
    if logged_in:
        headers["Authorization"] = f"Bearer {_create_token('staff', timedelta(minutes=5))}"
    before = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = _db
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as client:
            yield client
    finally:
        if before is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = before


async def press(sessions, patient_id: int, button: str) -> dict:
    async with staff_screen(sessions) as client:
        response = await client.post(f"/api/patients/{patient_id}/{button}")
    assert response.status_code == 200, response.text
    return response.json()


async def _registered(sessions, line_id: str | None, *, enabled: bool = True) -> int:
    async with sessions() as db:
        patient = Patient(
            name=NAME, reading=READING, phone=PHONE, birth_date=BIRTH, line_id=line_id, line_autopilot_enabled=enabled
        )
        db.add(patient)
        await db.commit()
        return patient.id


async def _rows(sessions, model) -> list:
    async with sessions() as db:
        return list((await db.execute(select(model).order_by(model.id))).scalars().all())


# ─── LINE の受け口に届く ───


def event(uid: str, kind: str, value: str = "") -> dict:
    """LINE から届く1件。kind は text / button / image / sticker / location / follow。"""
    base = {
        "webhookEventId": f"ev-{uuid4().hex}",
        "replyToken": f"rt-{uuid4().hex}",
        "source": {"userId": uid},
    }
    if kind == "text":
        return {**base, "type": "message", "message": {"type": "text", "text": value}}
    if kind == "button":
        return {**base, "type": "postback", "postback": {"data": value}}
    if kind == "follow":
        return {**base, "type": "follow"}
    return {**base, "type": "message", "message": {"id": uuid4().hex, "type": kind}}


class Outside:
    """院の外へ出たもの（LINE・AI への通信）を全部覚える。"""

    def __init__(self):
        self.calls: list[str] = []
        self.sent: list[dict] = []
        self.parsed = 0
        self.parse: dict = {}

    @property
    def text(self) -> str:
        return "\n".join(str(message.get("text") or "") for message in self.sent)


@asynccontextmanager
async def outside_world(sessions, rollout: str):
    world = Outside()

    async def fake_post(_client, url, **kwargs):
        world.calls.append(f"POST {url}")
        world.sent.extend((kwargs.get("json") or {}).get("messages") or [])
        return type("Response", (), {"status_code": 200, "text": "{}", "json": lambda self: {}})()

    async def fake_get(_client, url, **_kwargs):
        world.calls.append(f"GET {url}")
        return type("Response", (), {"status_code": 200, "text": "{}", "json": lambda self: {"displayName": NAME}})()

    async def fake_parse(*_args, **_kwargs):
        world.parsed += 1
        return {**_BASE_PARSE, **world.parse}

    with ExitStack() as stack:
        stack.enter_context(patch("app.api.line.async_session", sessions))
        stack.enter_context(patch("app.api.line.settings.line_autopilot_enabled", True))
        stack.enter_context(patch("app.api.line.settings.line_inbox_rollout", rollout))
        stack.enter_context(patch("app.api.line._verify_signature", new=Mock()))
        stack.enter_context(patch("app.services.line_reply.settings.line_channel_access_token", "test-token"))
        stack.enter_context(patch("httpx.AsyncClient.post", new=fake_post))
        stack.enter_context(patch("httpx.AsyncClient.get", new=fake_get))
        stack.enter_context(patch("app.api.line.parse_line_message", new=fake_parse))
        yield world


async def _webhook(sessions, *events: dict) -> None:
    request = SimpleNamespace(body=AsyncMock(return_value=json.dumps({"events": list(events)}).encode()))
    async with sessions() as db:
        await line.line_webhook(request, db, "signature")


async def deliver(sessions, one: dict, *, rollout: str, parse: dict | None = None) -> Outside:
    """受け口に1件届き、受信箱に入ったなら処理するところまで。"""
    async with outside_world(sessions, rollout) as world:
        world.parse = parse or {}
        await _webhook(sessions, one)
        await line.process_pending_line_events()
    return world


@pytest.fixture
def recording_on(monkeypatch):
    def turn_on(sessions) -> None:
        monkeypatch.setattr(autopilot_log, "ENABLED", True)
        monkeypatch.setattr(autopilot_log, "session_factory", lambda: sessions)

    return turn_on


async def _saved_state(sessions, uid: str) -> tuple[str | None, dict]:
    async with sessions() as db:
        state = (await db.execute(select(LineUserState).where(LineUserState.line_user_id == uid))).scalar_one_or_none()
        return (state.current_step, state.context_data) if state else (None, {})


ALL_ROUTES = pytest.mark.parametrize("rollout", ["legacy", "autopilot", "all"])
WAYS_TO_WRITE = {
    "text": ("text", "明日の10時に予約したいです"),
    "old_button": ("button", "action=confirm&form=booking&answer=yes"),
    "keyword": ("text", line.AUTOPILOT_SETUP_KEYWORD),
    "image": ("image", ""),
    "sticker": ("sticker", ""),
    "location": ("location", ""),
    "follow": ("follow", ""),
}


# ─── 止めた人には何もしない（A12・A8・CD65） ───


@ALL_ROUTES
@pytest.mark.parametrize("way", list(WAYS_TO_WRITE))
@pytest.mark.asyncio
async def test_a_stopped_patient_gets_nothing(recording_on, way, rollout):
    """文字・古いボタン・合言葉・画像・スタンプ・位置・友だち追加のどれにも、返信・AI・記録・通知が無い。会話の状態も動かさない。"""
    async with clinic() as (sessions, _ids):
        recording_on(sessions)
        uid, patient_id = await _patient(sessions)
        await press(sessions, patient_id, STOP)
        before = await _saved_state(sessions, uid)
        world = await deliver(sessions, event(uid, *WAYS_TO_WRITE[way]), rollout=rollout)
        after = await _saved_state(sessions, uid)
        notices = await _rows(sessions, NotificationLog)
        records = await _rows(sessions, LineAutopilotLog)
        inbox = await _rows(sessions, LineWebhookEvent)

    assert world.calls == [] and world.parsed == 0
    assert after == before
    assert notices == [] and records == []
    # 受信箱の終わり方も A8 の人と同じ：autopilot の受け方では箱に入れない・all では入れて済みにする
    assert [record.status for record in inbox] == (["done"] if rollout == "all" else [])


@ALL_ROUTES
@pytest.mark.parametrize("way", ["text", "old_button", "keyword", "image"])
@pytest.mark.asyncio
async def test_the_same_patient_is_answered_when_not_stopped(way, rollout):
    """上の確かめが空振りしていないこと：止めていなければ、同じ1件に返事をする。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        world = await deliver(sessions, event(uid, *WAYS_TO_WRITE[way]), rollout=rollout)

    assert world.sent


@ALL_ROUTES
@pytest.mark.asyncio
async def test_a_stopped_patient_is_answered_again_after_the_staff_resumes(rollout):
    async with clinic() as (sessions, _ids):
        uid, patient_id = await _patient(sessions)
        await press(sessions, patient_id, STOP)
        await press(sessions, patient_id, RESUME)
        world = await deliver(sessions, event(uid, "text", "明日の10時に予約したいです"), rollout=rollout)

    assert world.sent and world.parsed == 1


@pytest.mark.asyncio
async def test_one_stopped_patient_is_enough_when_a_line_is_on_two_patients():
    """同じ LINE が2人の患者に付いていて片方が止まっている：何もしない（止めたのに返事が出る方を避ける・Claude Code が決めたこと）。"""
    async with clinic() as (sessions, _ids):
        uid = f"U-{uuid4().hex}"
        stopped = await _registered(sessions, uid)
        await _registered(sessions, uid)
        await press(sessions, stopped, STOP)
        world = await deliver(sessions, event(uid, "text", "明日の10時に予約したいです"), rollout="autopilot")

    assert world.calls == [] and world.parsed == 0


# ─── 止めたとき、途中の会話を捨てる（CD65） ───


async def _ask_new_booking(sessions, uid: str, day: date) -> str:
    """新しい予約の確認まで進め、［はい］のボタンの中身を返す。"""
    world = await deliver(
        sessions, event(uid, "text", f"{day.month}/{day.day}の15時から予約したいです"),
        rollout="autopilot", parse={"intent": "new", "date": day.isoformat(), "time": "15:00"},
    )
    assert (await _saved_state(sessions, uid))[0] == "autopilot_booking_confirm", world.text
    return next(button["data"] for button in _buttons(world.sent) if button.get("label") == "はい")


@pytest.mark.asyncio
async def test_an_old_confirmation_does_not_come_back_after_resuming():
    """予約の確認の途中で止める → 下書き・確認・溜まった文を捨てる。動かしたあとに前の［はい］を押しても予約は入らない。"""
    from tests.test_line_change_buttons_real_db import _setup

    async with clinic() as (sessions, _ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        yes = await _ask_new_booking(sessions, uid, _day(9))
        await press(sessions, patient_id, STOP)
        mode, context = await _saved_state(sessions, uid)
        while_stopped = await deliver(sessions, event(uid, "button", yes), rollout="autopilot")
        await press(sessions, patient_id, RESUME)
        by_button = await deliver(sessions, event(uid, "button", yes), rollout="autopilot")
        by_word = await deliver(sessions, event(uid, "text", "はい"), rollout="autopilot", parse=YES)
        booked = await _rows(sessions, Reservation)

    assert mode == "idle"
    assert not context.get("draft") and not context.get("last_prompt") and not context.get("conversation_history")
    assert while_stopped.calls == []
    assert booked == [], f"{by_button.text}\n{by_word.text}"
    assert "終了" in by_button.text, by_button.text


@pytest.mark.asyncio
async def test_stopping_works_at_once_even_while_a_message_is_being_answered():
    """1通を処理している最中に止める：処理が終わるのを待たせずに止まる。その1通が残した確認も、動かしたあとには生きていない。"""
    async with clinic() as (sessions, _ids):
        uid, patient_id = await _patient(sessions)
        await _set_state(sessions, uid, "idle", {})
        async with sessions() as working:
            await line_state.peek_user_state(working, uid, wait_for_turn=True)  # 処理中の1通が会話を握っている
            await line_state.set_user_mode(working, uid, "autopilot_booking_confirm")
            await line_state.merge_user_draft(working, uid, {"autopilot_offer": {"offer_id": "left"}})
            stopped = await asyncio.wait_for(press(sessions, patient_id, STOP), timeout=10)
            await working.commit()
        while_stopped = await deliver(sessions, event(uid, "text", "はい"), rollout="autopilot", parse=YES)
        await press(sessions, patient_id, RESUME)
        mode, context = await _saved_state(sessions, uid)

    assert stopped["line_autopilot_stopped"] is True
    assert while_stopped.calls == []
    assert mode == "idle" and not context.get("draft")


# ─── すでに受け取って処理待ちの1通は、処理する時点の状態で決める ───


@pytest.mark.parametrize(
    "button, text",
    [(STOP, "明日の10時に予約したいです"), (STOP, "ありがとうございました"), ("line-unlink", "すみません、10分遅れます")],
)
@pytest.mark.asyncio
async def test_a_message_waiting_in_the_inbox_is_dropped_when_the_staff_acts_before_it_is_handled(button, text):
    async with clinic() as (sessions, _ids):
        uid, patient_id = await _patient(sessions)
        async with outside_world(sessions, "autopilot"):
            await _webhook(sessions, event(uid, "text", text))
            waiting = [record.status for record in await _rows(sessions, LineWebhookEvent)]
        await press(sessions, patient_id, button)
        async with outside_world(sessions, "autopilot") as world:
            await line.process_pending_line_events()
        inbox = await _rows(sessions, LineWebhookEvent)

    assert waiting == ["pending"]
    assert world.calls == [] and world.parsed == 0
    assert [record.status for record in inbox] == ["done"]


@pytest.mark.asyncio
async def test_a_booking_wish_waiting_in_the_inbox_after_the_unlink_starts_the_identity_check():
    """連携を外した人は、つながっていない人と同じ。予約の話なら本人確認から始める（A13・A14）。前の患者さんとして扱わない。"""
    async with clinic() as (sessions, _ids):
        uid, patient_id = await _patient(sessions)
        async with outside_world(sessions, "autopilot"):
            await _webhook(sessions, event(uid, "text", "明日の10時に予約したいです"))
        await press(sessions, patient_id, "line-unlink")
        async with outside_world(sessions, "autopilot") as world:
            await line.process_pending_line_events()

    assert "お名前" in world.text and "電話番号" in world.text
    assert world.parsed == 0


@pytest.mark.asyncio
async def test_a_message_that_failed_once_is_not_answered_when_it_is_retried_after_the_stop():
    """途中で失敗してやり直しを待っている1通：そのあいだに止めたら、やり直しでも返事・AI・おわび・知らせが無い。"""
    async with clinic() as (sessions, _ids):
        uid, patient_id = await _patient(sessions)
        async with outside_world(sessions, "autopilot") as first:
            await _webhook(sessions, event(uid, "text", "明日の10時に予約したいです"))
            with patch("app.api.line._handle_text_message", new=AsyncMock(side_effect=RuntimeError("見本の不調"))):
                await line.process_pending_line_events()
            waiting = [(record.status, record.attempts) for record in await _rows(sessions, LineWebhookEvent)]
        await press(sessions, patient_id, STOP)
        async with outside_world(sessions, "autopilot") as world:
            await line.process_pending_line_events()
        inbox = [(record.status, record.attempts) for record in await _rows(sessions, LineWebhookEvent)]
        notices = await _rows(sessions, NotificationLog)

    assert first.calls == [] and waiting == [("pending", 1)]
    assert world.calls == [] and world.parsed == 0 and notices == []
    assert inbox == [("done", 2)]


@pytest.mark.asyncio
async def test_a_given_up_message_of_a_stopped_patient_makes_no_notice():
    """やり直しの上限まで止まった1通の知らせも、止めた人の分は作らない（A8 の人と同じ・スタッフが手で返している）。"""
    async with clinic() as (sessions, _ids):
        uid, patient_id = await _patient(sessions)
        await press(sessions, patient_id, STOP)
        with patch("app.api.line.async_session", sessions), patch(
            "app.api.line.push_developer_sos_alert", new=AsyncMock()
        ) as alert:
            await line._report_given_up_event(uid)
        notices = await _rows(sessions, NotificationLog)

    assert notices == []
    assert alert.await_count == 0


# ─── 別の LINE から同じ人として登録しようとしたとき ───

# 本人確認の2つの照合：電話番号と、読み仮名＋生年月日
WAYS_TO_IDENTIFY = {
    "phone": ("autopilot_setup_name_phone", {}, f"{NAME} {PHONE}"),
    "reading": (
        "autopilot_setup_reading_birth",
        {"setup_name": NAME, "setup_phone": "09000000001"},
        f"{READING} 1990-04-01",
    ),
}
BOTH_WAYS = pytest.mark.parametrize("way", list(WAYS_TO_IDENTIFY))


async def identify(sessions, uid: str, way: str) -> Outside:
    mode, draft, words = WAYS_TO_IDENTIFY[way]
    await _set_state(sessions, uid, mode, dict(draft))
    return await deliver(
        sessions, event(uid, "text", words), rollout="autopilot",
        parse={"intent": "other", "has_reservation_intent": False},
    )


@BOTH_WAYS
@pytest.mark.asyncio
async def test_a_stopped_patient_cannot_be_linked_from_another_line(way):
    """止めたまま前の LINE を外した患者さん：新しい LINE で同じ人と分かっても、つながず電話を案内する（CD65・CD67）。"""
    async with clinic() as (sessions, _ids):
        first, second = f"U-{uuid4().hex}", f"U-{uuid4().hex}"
        patient_id = await _registered(sessions, first)
        await press(sessions, patient_id, STOP)
        async with sessions() as db:
            (await db.get(Patient, patient_id)).line_id = None
            await db.commit()
        world = await identify(sessions, second, way)
        patients = await _rows(sessions, Patient)
        mode, context = await _saved_state(sessions, second)

    assert "医院に直接お電話ください" in world.text, world.text
    assert "連携が完了" not in world.text and NAME not in world.text
    assert [(p.id, p.line_id) for p in patients] == [(patient_id, None)]
    assert mode == "idle" and not context.get("draft")


# ─── スタッフの画面（口・権限・記録） ───


@pytest.mark.asyncio
async def test_the_patient_list_tells_who_is_linked_and_who_is_stopped():
    async with clinic() as (sessions, _ids):
        _uid, linked = await _patient(sessions)
        unlinked = await _registered(sessions, None, enabled=False)
        old_link = await _registered(sessions, f"U-{uuid4().hex}", enabled=False)
        stopped = await press(sessions, linked, STOP)
        async with staff_screen(sessions) as client:
            rows = {row["id"]: row for row in (await client.get("/api/patients/")).json()["items"]}
        resumed = await press(sessions, linked, RESUME)

    def shown(row: dict) -> tuple:
        return row["line_linked"], row["line_autopilot_stopped"]

    assert shown(stopped) == shown(rows[linked]) == (True, True)
    assert shown(resumed) == (True, False)
    assert shown(rows[unlinked]) == (False, False)
    assert shown(rows[old_link]) == (True, False), "LINE の印だけあって、登録が済んでいない人"


@pytest.mark.asyncio
async def test_stopping_and_resuming_are_recorded_without_the_line_id():
    async with clinic() as (sessions, _ids):
        uid, patient_id = await _patient(sessions)
        await press(sessions, patient_id, STOP)
        await press(sessions, patient_id, STOP)  # 二度押し。止まったままで、記録は増やさない
        await press(sessions, patient_id, RESUME)
        logs = await _rows(sessions, AuditLog)

    assert [(log.action, log.operator, log.target_id) for log in logs] == [
        ("STOP_LINE_AUTOPILOT", OPERATOR, patient_id),
        ("RESUME_LINE_AUTOPILOT", OPERATOR, patient_id),
    ]
    assert all(uid not in json.dumps(log.detail or {}) for log in logs)


@pytest.mark.parametrize("button", [STOP, RESUME, "line-unlink"])
@pytest.mark.asyncio
async def test_the_buttons_need_a_staff_login_and_an_existing_patient(button):
    async with clinic() as (sessions, _ids):
        _uid, patient_id = await _patient(sessions)
        async with staff_screen(sessions, logged_in=False) as client:
            without_login = await client.post(f"/api/patients/{patient_id}/{button}")
        async with staff_screen(sessions) as client:
            unknown = await client.post(f"/api/patients/{patient_id + 1000}/{button}")
        patient = (await _rows(sessions, Patient))[0]

    assert without_login.status_code == 401
    assert unknown.status_code == 404 and "患者が見つかりません" in unknown.text
    assert patient.line_id and patient.line_autopilot_enabled


@pytest.mark.parametrize("button", [STOP, "line-unlink"])
@pytest.mark.asyncio
async def test_there_is_nothing_to_stop_or_unlink_without_a_line(button):
    """画面を開いたままの間に、別の端末で連携が外れていたとき：何も変えず、理由を返す。"""
    async with clinic() as (sessions, _ids):
        patient_id = await _registered(sessions, None, enabled=False)
        async with staff_screen(sessions) as client:
            response = await client.post(f"/api/patients/{patient_id}/{button}")
        logs = await _rows(sessions, AuditLog)

    assert response.status_code == 400 and "LINE" in response.json()["detail"]
    assert logs == []


@pytest.mark.asyncio
async def test_the_patient_edit_form_does_not_change_the_stop():
    """患者さんの編集の保存（PUT）で、止めた印が外れない・付かない。"""
    async with clinic() as (sessions, _ids):
        _uid, patient_id = await _patient(sessions)
        await press(sessions, patient_id, STOP)
        async with staff_screen(sessions) as client:
            saved = await client.put(
                f"/api/patients/{patient_id}",
                json={"last_name": "記録", "first_name": "太郎", "line_autopilot_stopped": False},
            )

    assert saved.status_code == 200 and saved.json()["line_autopilot_stopped"] is True
