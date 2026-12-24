"""スタッフが予約を動かした・取り消したことを、［LINEで知らせる］を押したときだけ患者さんの LINE に送る。

オーナーの判断 2026-12-23（docs/line-autopilot/01_正解の一覧.md の N2、03 の CD69・CD70）：
  - 自動では送らない。押すと送る文を見せ、確かめてから送る。文は決まった文に、いまの予約の事実だけを入れる（AI は使わない）
  - LINE とつながっている患者さんの予約にだけ使える。自動の返事を止めた人（A12）にも使える
  - 送れなかったら送れたと言わず、お電話でのお知らせを促す。同じ知らせを続けて2回送らない

本物の PostgreSQL を通す。LINE への通信はすべて差し替え、本物には送らない。
"""
from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.api.auth import _create_token
from app.models.audit_log import AuditLog
from app.models.patient import Patient
from app.models.practitioner import Practitioner
from app.models.reservation import Reservation
from app.utils.datetime_jst import JST
from tests.test_line_change_cancel_real_db import (
    TOKITA,
    UEDA,
    YES,
    _at,
    _book,
    _buttons,
    _day,
    _patient,
    _reservation,
    clinic,
)
from tests.test_line_staff_stop_real_db import (
    OPERATOR,
    STOP,
    _rows,
    _saved_state,
    deliver,
    event,
    press,
    staff_screen,
)

SENT, FAILED = "NOTIFY_BY_LINE", "NOTIFY_BY_LINE_FAILED"
WEEKDAYS = "月火水木金土日"


def _day_label(day) -> str:
    return f"{day.month}/{day.day}({WEEKDAYS[day.weekday()]})"


# ─── LINE の側（差し替え） ───


class LineServer:
    """LINE の送信と友だちの確かめの口。push の答えは順に取り出し、尽きたら最後の答えを返し続ける。"""

    def __init__(self, push=(200,), profile=200, delay=0.0):
        self.answers = list(push)
        self.profile = profile
        self.delay = delay
        self.pushed: list[dict] = []  # 送信の口に来たもの（届かなかったものも含む）
        self.delivered: list[str] = []  # 患者さんに届いた文
        self.accepted: set[str] = set()

    async def post(self, _client, url, **kwargs):
        assert url == "https://api.line.me/v2/bot/message/push", url
        await asyncio.sleep(self.delay)
        body, key = kwargs["json"], kwargs["headers"].get("X-Line-Retry-Key")
        self.pushed.append({"to": body["to"], "messages": body["messages"], "key": key})
        if key and key in self.accepted:
            return _answer(409)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if answer in (200, "timeout_after_accept"):
            self.accepted.add(key)
            self.delivered += [message["text"] for message in body["messages"]]
        if isinstance(answer, str):
            raise httpx.ReadTimeout("見本の時間切れ")
        return _answer(answer)

    async def get(self, _client, url, **_kwargs):
        assert url.startswith("https://api.line.me/v2/bot/profile/"), url
        if self.profile == "timeout":
            raise httpx.ReadTimeout("見本の時間切れ")
        return _answer(self.profile)


def _answer(status: int):
    return type("Response", (), {"status_code": status, "text": "{}", "json": lambda self: {"displayName": "見本"}})()


@asynccontextmanager
async def line_server(**kwargs):
    server = LineServer(**kwargs)

    async def post(client, url, **kw):
        return await server.post(client, url, **kw)

    async def get(client, url, **kw):
        return await server.get(client, url, **kw)

    with ExitStack() as stack:
        stack.enter_context(patch("app.services.line_reply.settings.line_channel_access_token", "test-token"))
        stack.enter_context(patch("httpx.AsyncClient.post", new=post))
        stack.enter_context(patch("httpx.AsyncClient.get", new=get))
        yield server


# ─── スタッフの画面から押す（client.post は上で差し替えるので request を使う） ───


async def _call(sessions, method: str, path: str, body: dict | None = None) -> httpx.Response:
    async with staff_screen(sessions, logged_in=False) as client:
        return await client.request(method, path, json=body)


async def draft(sessions, reservation_id: int) -> httpx.Response:
    return await _call(sessions, "GET", f"/api/reservations/{reservation_id}/line-notice")


async def send_notice(sessions, reservation_id: int, text: str, patient_id: int = 0) -> httpx.Response:
    """patient_id は、画面が「◯◯さんのLINEに送る文」と見せた患者さん。"""
    body = {"text": text, "patient_id": patient_id}
    return await _call(sessions, "POST", f"/api/reservations/{reservation_id}/line-notice", body)


async def draft_and_send(sessions, reservation_id: int) -> httpx.Response:
    shown = await draft(sessions, reservation_id)
    assert shown.status_code == 200, shown.text
    return await send_notice(sessions, reservation_id, shown.json()["text"], shown.json()["patient_id"])


async def staff_moves(sessions, reservation_id: int, day, start: str, minutes: int = 60, practitioner_id=None) -> None:
    """予約表の［変更確定］と同じ口で動かす。"""
    begin = _at(day, start)
    response = await _call(sessions, "POST", f"/api/reservations/{reservation_id}/reschedule", {
        "new_start_time": begin.isoformat(),
        "new_end_time": (begin + timedelta(minutes=minutes)).isoformat(),
        "new_practitioner_id": practitioner_id,
    })
    assert response.status_code == 200, response.text


async def staff_cancels(sessions, reservation_id: int) -> None:
    """予約詳細の［キャンセル申請］→［キャンセル承認］と同じ口で取り消す。"""
    for button in ("cancel-request", "cancel-approve"):
        response = await _call(sessions, "POST", f"/api/reservations/{reservation_id}/{button}")
        assert response.status_code == 200, response.text


async def _set(sessions, reservation_id: int, **values) -> None:
    async with sessions() as db:
        reservation = await db.get(Reservation, reservation_id)
        for key, value in values.items():
            setattr(reservation, key, value)
        await db.commit()


async def _notice_logs(sessions) -> list[AuditLog]:
    return [row for row in await _rows(sessions, AuditLog) if row.action in (SENT, FAILED)]


# ─── 送る文の下書き（まだ送らない） ───


@pytest.mark.asyncio
async def test_after_a_move_the_draft_tells_the_new_slot_and_nothing_is_sent():
    """動かしただけ・下書きを見ただけでは何も送らない。文は、変更したことと、動かしたあとの日付・曜日・時刻・分数・担当。"""
    async with clinic() as (sessions, ids), line_server() as server:
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await staff_moves(sessions, own, day, "15:30", minutes=40, practitioner_id=ids["ueda"])
        shown = await draft(sessions, own)
        logs = await _notice_logs(sessions)

    assert shown.status_code == 200, shown.text
    assert shown.json() == {
        "text": f"ご予約を変更しました。\n{_day_label(day)} 15:30〜16:10（40分・担当: {UEDA}）\nご来院をお待ちしております。",
        "already_sent_at": None,
        "patient_id": patient_id,
        "patient_name": "記録 太郎",
    }
    assert server.pushed == [] and logs == []


@pytest.mark.asyncio
async def test_after_a_cancel_the_draft_tells_the_cancelled_slot():
    async with clinic() as (sessions, ids), line_server() as server:
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await staff_cancels(sessions, own)
        shown = await draft(sessions, own)

    assert shown.status_code == 200, shown.text
    assert shown.json()["text"] == f"{_day_label(day)} 13:00〜14:00（60分・担当: {TOKITA}）のご予約をキャンセルしました。"
    assert server.pushed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["time", "length", "practitioner", "memo"])
async def test_the_draft_says_changed_only_when_the_slot_was_changed(edit):
    """予約詳細の［編集］→［保存］：日時・分数・担当を直したら「変更しました」。備考だけの直しでは、変えたと言わず今の内容を伝える。"""
    async with clinic() as (sessions, ids), line_server():
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        body = {
            "time": {"start_time": _at(day, "14:00").isoformat(), "end_time": _at(day, "15:00").isoformat()},
            "length": {"end_time": _at(day, "14:30").isoformat()},
            "practitioner": {"practitioner_id": ids["ueda"]},
            "memo": {"notes": "見本の備考"},
        }[edit]
        saved = await _call(sessions, "PUT", f"/api/reservations/{own}", body)
        assert saved.status_code == 200, saved.text
        text = (await draft(sessions, own)).json()["text"]

    assert text.startswith("ご予約を変更しました。") == (edit != "memo"), text
    assert _day_label(day) in text and "見本の備考" not in text
    if edit == "memo":
        assert text.startswith("ご予約の内容をお知らせします。"), text


@pytest.mark.asyncio
async def test_the_draft_has_no_patient_name():
    """今の LINE の返事と同じで、文に患者さんの名前を入れない。"""
    async with clinic() as (sessions, ids), line_server():
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        text = (await draft(sessions, own)).json()["text"]
    assert "記録" not in text and "太郎" not in text


# ─── 出してよい相手 ───


@pytest.mark.asyncio
async def test_a_patient_without_line_and_a_reservation_without_patient_are_refused():
    async with clinic() as (sessions, ids), line_server() as server:
        day = _day(9)
        async with sessions() as db:
            patient = Patient(name="見本 次郎")
            db.add(patient)
            await db.commit()
            patient_id = patient.id
        no_line = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        no_patient = await _book(sessions, None, ids["tokita"], day, "15:00")
        answers = [
            answer
            for reservation_id in (no_line, no_patient)
            for answer in (await draft(sessions, reservation_id), await send_notice(sessions, reservation_id, "見本"))
        ]

    assert [answer.status_code for answer in answers] == [409] * 4
    assert all("LINE" in answer.json()["detail"] and "お電話" in answer.json()["detail"] for answer in answers)
    assert server.pushed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["PENDING", "HOLD", "REJECTED", "EXPIRED", "CANCEL_REQUESTED", "CHANGE_REQUESTED"])
async def test_a_reservation_that_is_not_settled_is_refused(status):
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        await _set(sessions, own, status=status)
        answers = [await draft(sessions, own), await send_notice(sessions, own, "見本")]
    assert [answer.status_code for answer in answers] == [409, 409]
    assert all(answer.json()["detail"] for answer in answers)
    assert server.pushed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["CONFIRMED", "CANCELLED"])
async def test_a_past_reservation_is_refused(status):
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        start = datetime.now(JST) - timedelta(minutes=1)
        await _set(sessions, own, status=status, start_time=start, end_time=start + timedelta(hours=1))
        answers = [await draft(sessions, own), await send_notice(sessions, own, "見本")]
    assert [answer.status_code for answer in answers] == [409, 409]
    assert all("過ぎ" in answer.json()["detail"] for answer in answers)
    assert server.pushed == []


@pytest.mark.asyncio
async def test_an_unknown_reservation_is_not_found():
    async with clinic() as (sessions, _ids), line_server():
        answers = [await draft(sessions, 999999), await send_notice(sessions, 999999, "見本")]
    assert [answer.status_code for answer in answers] == [404, 404]


@pytest.mark.asyncio
async def test_a_stopped_patient_can_still_be_told():
    """自動の返事を止めた人にも送れる（CD70）。止めはそのまま。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await press(sessions, patient_id, STOP)
        async with line_server() as server:
            await staff_moves(sessions, own, day, "15:00")
            answer = await draft_and_send(sessions, own)
        async with sessions() as db:
            stopped = (await db.get(Patient, patient_id)).line_autopilot_stopped
    assert answer.status_code == 200, answer.text
    assert len(server.delivered) == 1 and stopped is True


@pytest.mark.asyncio
async def test_an_approved_change_is_told_from_the_new_reservation_only():
    """［変更承認］は、前の予約を取消・新しい予約を確定にする。前の予約からは「キャンセルしました」と送れない。"""
    async with clinic() as (sessions, ids), line_server() as server:
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        old = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        asked = await _call(sessions, "POST", f"/api/reservations/{old}/change-request", {
            "new_start_time": _at(day, "16:00").isoformat(), "new_end_time": _at(day, "17:00").isoformat(),
        })
        assert asked.status_code == 200, asked.text
        approved = await _call(sessions, "POST", f"/api/reservations/{old}/change-approve")
        assert approved.status_code == 200, approved.text
        refused = [await draft(sessions, old), await send_notice(sessions, old, "見本")]
        shown = await draft(sessions, approved.json()["new_reservation_id"])

    assert [answer.status_code for answer in refused] == [409, 409]
    assert "別の予約" in refused[0].json()["detail"]
    assert shown.json()["text"].startswith("ご予約を変更しました。\n") and "16:00〜17:00" in shown.json()["text"]
    assert server.pushed == []


async def staff_transfers(sessions, reservation_id: int, practitioner_id: int) -> int:
    """職員勤務スケジュールの［振替する］と同じ口。新しい予約の番号を返す。"""
    async with staff_screen(sessions, logged_in=False) as client:
        answer = await client.request(
            "POST", f"/api/practitioner-schedules/reservations/{reservation_id}/transfer",
            json={"new_practitioner_id": practitioner_id},
            headers={"Authorization": f"Bearer {_create_token('admin', timedelta(minutes=5))}"},
        )
    assert answer.status_code == 200, answer.text
    return answer.json()["id"]


@pytest.mark.asyncio
async def test_a_transferred_reservation_is_told_from_the_new_reservation_only():
    """担当の振替も同じ。新しい担当の予約から「変更しました」と送る（元の担当へ振り替え直しても）。"""
    async with clinic() as (sessions, ids), line_server():
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        first = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        second = await staff_transfers(sessions, first, ids["ueda"])
        shown = await draft(sessions, second)
        third = await staff_transfers(sessions, second, ids["tokita"])
        refused = [await draft(sessions, first), await draft(sessions, second)]
        shown_again = await draft(sessions, third)
    assert shown.json()["text"].startswith("ご予約を変更しました。\n") and UEDA in shown.json()["text"], shown.text
    assert shown_again.json()["text"].startswith("ご予約を変更しました。\n") and TOKITA in shown_again.json()["text"]
    assert all(answer.status_code == 409 and "別の予約" in answer.json()["detail"] for answer in refused)


@pytest.mark.asyncio
async def test_a_transferred_reservation_that_is_cancelled_later_can_be_told():
    """振り替えたあとの予約には、前の予約の備考（振替の印つき）が写る。それで「別の予約に変わった」と読み違えない。"""
    async with clinic() as (sessions, ids), line_server():
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        first = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        second = await staff_transfers(sessions, first, ids["ueda"])
        await staff_cancels(sessions, second)
        shown = await draft(sessions, second)
    assert shown.status_code == 200, shown.text
    assert shown.json()["text"].endswith("のご予約をキャンセルしました。") and UEDA in shown.json()["text"]


# ─── 送る・送れなかった ───


@pytest.mark.asyncio
async def test_sending_pushes_exactly_the_shown_text_once_to_that_patient():
    async with clinic() as (sessions, ids), line_server() as server:
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await staff_moves(sessions, own, day, "15:00")
        shown = (await draft(sessions, own)).json()["text"]
        answer = await send_notice(sessions, own, shown, patient_id)
        again = (await draft(sessions, own)).json()

    assert answer.status_code == 200, answer.text
    assert [(push["to"], push["messages"]) for push in server.pushed] == [(uid, [{"type": "text", "text": shown}])]
    assert again["already_sent_at"] and answer.json()["sent_at"]
    assert abs(datetime.fromisoformat(again["already_sent_at"]) - datetime.now(JST)) < timedelta(minutes=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("push", [400, 429, 500, "timeout"])
async def test_a_failed_push_is_not_called_sent_and_asks_for_a_phone_call(push):
    """LINE が受け取らない・今月の送れる数を超えた・時間切れ：送れたと言わず、お電話を促す。あとで押し直せる。"""
    async with clinic() as (sessions, ids), line_server(push=(push, 200)) as server:
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        failed = await draft_and_send(sessions, own)
        after_failure = (await draft(sessions, own)).json()
        actions = [row.action for row in await _notice_logs(sessions)]
        retried = await draft_and_send(sessions, own)

    assert failed.status_code >= 400
    assert "送れませんでした" in failed.json()["detail"] and "お電話" in failed.json()["detail"]
    assert after_failure["already_sent_at"] is None and actions == [FAILED]
    assert retried.status_code == 200, retried.text
    assert len(server.delivered) == 1


@pytest.mark.asyncio
async def test_no_access_token_is_not_called_sent():
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        with patch("app.services.line_reply.settings.line_channel_access_token", ""):
            answer = await draft_and_send(sessions, own)
    assert answer.status_code >= 400 and "お電話" in answer.json()["detail"]
    assert server.pushed == []


@pytest.mark.asyncio
async def test_a_patient_who_is_not_a_friend_is_not_called_sent():
    """友だちから外れた・ブロックした人への送信は、LINE が「受け取った」と答えるので、送る前に友だちかを確かめる。"""
    async with clinic() as (sessions, ids), line_server(profile=404) as server:
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        answer = await draft_and_send(sessions, own)
        actions = [row.action for row in await _notice_logs(sessions)]
    assert answer.status_code >= 400 and "お電話" in answer.json()["detail"]
    assert server.pushed == [] and actions == [FAILED]


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [429, 500, "timeout"])
async def test_a_trouble_in_the_friend_check_does_not_block_the_notice(profile):
    """友だちかを確かめる口の側の不調（404 以外）では止めない。"""
    async with clinic() as (sessions, ids), line_server(profile=profile) as server:
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        answer = await draft_and_send(sessions, own)
    assert answer.status_code == 200, answer.text
    assert len(server.delivered) == 1


# ─── 同じ知らせを続けて2回送らない ───


@pytest.mark.asyncio
async def test_a_second_press_does_not_send_again():
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        text = (await draft(sessions, own)).json()["text"]
        first, second = [await send_notice(sessions, own, text, patient_id) for _ in range(2)]
        actions = [row.action for row in await _notice_logs(sessions)]
    assert (first.status_code, second.status_code) == (200, 409)
    assert "すでに" in second.json()["detail"]
    assert len(server.pushed) == 1 and actions == [SENT]


@pytest.mark.asyncio
async def test_presses_at_the_same_time_from_several_screens_send_only_once():
    async with clinic() as (sessions, ids), line_server(delay=0.3) as server:
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        text = (await draft(sessions, own)).json()["text"]
        answers = await asyncio.gather(*(send_notice(sessions, own, text, patient_id) for _ in range(4)))
    assert sorted(answer.status_code for answer in answers) == [200, 409, 409, 409]
    assert len(server.pushed) == 1


@pytest.mark.asyncio
async def test_a_retry_after_a_timeout_does_not_reach_the_patient_twice():
    """LINE は受け取ったのに答えが返らなかった：押し直しても患者さんには1通だけ。押し直したほうは「送れた」になる。"""
    async with clinic() as (sessions, ids), line_server(push=("timeout_after_accept", 200)) as server:
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        failed, retried = await draft_and_send(sessions, own), await draft_and_send(sessions, own)
        actions = [row.action for row in await _notice_logs(sessions)]
    assert failed.status_code >= 400 and retried.status_code == 200, retried.text
    assert len(server.pushed) == 2 and len(server.delivered) == 1
    assert actions == [FAILED, SENT]


@pytest.mark.asyncio
async def test_each_new_move_can_be_told_again_even_back_to_the_first_slot():
    """動かし直したら、また知らせられる。15:00 → 16:00 → 15:00 と戻したときも、最後の知らせが今の予約と合う。"""
    async with clinic() as (sessions, ids), line_server() as server:
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        for start in ("15:00", "16:00", "15:00"):
            await staff_moves(sessions, own, day, start)
            answer = await draft_and_send(sessions, own)
            assert answer.status_code == 200, answer.text
        await staff_cancels(sessions, own)
        cancelled = await draft_and_send(sessions, own)
    assert cancelled.status_code == 200, cancelled.text
    assert [text.split("\n")[1][:len(_day_label(day)) + 6] for text in server.delivered[:3]] == [
        f"{_day_label(day)} 15:00", f"{_day_label(day)} 16:00", f"{_day_label(day)} 15:00",
    ]
    assert server.delivered[3].endswith("キャンセルしました。") and len(server.delivered) == 4


@pytest.mark.asyncio
async def test_a_reservation_given_to_another_patient_can_be_told_to_that_patient():
    """知らせたあとに患者さんを直した予約：日時が同じでも、直したあとの患者さんにはまだ知らせていない。"""
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, first = await _patient(sessions)
        other_uid, other = await _patient(sessions)
        own = await _book(sessions, first, ids["tokita"], _day(9), "13:00")
        assert (await draft_and_send(sessions, own)).status_code == 200
        await _set(sessions, own, patient_id=other)
        answer = await draft_and_send(sessions, own)
    assert answer.status_code == 200, answer.text
    assert [push["to"] for push in server.pushed][1:] == [other_uid]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["edit", "direct"])
async def test_the_text_shown_for_one_patient_is_never_sent_to_another(route):
    """「◯◯さんのLINEに送る文」を見せたあとに、別の端末で患者さんが付け替えられた：文は同じでも送らず、
    いまの患者さんの名前で出し直して見直してもらう（1人の知らせを別の人へ送らない）。"""
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, first = await _patient(sessions)
        other_uid = f"U-{uuid4().hex}"
        async with sessions() as db:
            other = Patient(name="見本 次郎", line_id=other_uid, line_autopilot_enabled=True)
            db.add(other)
            await db.commit()
        own = await _book(sessions, first, ids["tokita"], _day(9), "13:00")
        shown = (await draft(sessions, own)).json()
        if route == "edit":  # 予約詳細の［編集］→［保存］
            saved = await _call(sessions, "PUT", f"/api/reservations/{own}", {"patient_id": other.id})
            assert saved.status_code == 200, saved.text
        else:
            await _set(sessions, own, patient_id=other.id)
        stale = await send_notice(sessions, own, shown["text"], first)
        pushed_to_the_wrong_one = list(server.pushed)
        again = (await draft(sessions, own)).json()
        sent = await send_notice(sessions, own, again["text"], again["patient_id"])

    assert again["text"] == shown["text"], "文だけでは、誰あてかの違いが分からない"
    assert pushed_to_the_wrong_one == []
    assert stale.status_code == 409 and "変わりました" in stale.json()["detail"], stale.text
    assert (again["patient_id"], again["patient_name"]) == (other.id, "見本 次郎")
    assert sent.status_code == 200 and [push["to"] for push in server.pushed] == [other_uid]


@pytest.mark.asyncio
async def test_the_notice_goes_to_the_line_the_patient_is_linked_to_now():
    """文を見せたあとに連携が外れた・別の LINE につなぎ直された：外した LINE には送らない。"""
    async with clinic() as (sessions, ids), line_server() as server:
        old_uid, patient_id = await _patient(sessions)
        new_uid = f"U-{uuid4().hex}"
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")
        shown = (await draft(sessions, own)).json()
        async with staff_screen(sessions) as client:
            unlinked = await client.request("POST", f"/api/patients/{patient_id}/line-unlink")
        assert unlinked.status_code == 200, unlinked.text
        async with sessions() as db:  # 外した LINE は、別の患者さんが使い始めた
            db.add(Patient(name="見本 次郎", line_id=old_uid, line_autopilot_enabled=True))
            await db.commit()
        refused = await send_notice(sessions, own, shown["text"], patient_id)
        async with sessions() as db:
            (await db.get(Patient, patient_id)).line_id = new_uid
            await db.commit()
        sent = await send_notice(sessions, own, shown["text"], patient_id)

    assert refused.status_code == 409 and "お電話" in refused.json()["detail"]
    assert sent.status_code == 200, sent.text
    assert [push["to"] for push in server.pushed] == [new_uid]


@pytest.mark.asyncio
async def test_the_shown_text_is_not_sent_after_the_reservation_moved_again():
    """文を見せたあとに別の端末で動いた：見せていない内容も、古い内容も送らず、見直してもらう（B1）。"""
    async with clinic() as (sessions, ids), line_server() as server:
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        shown = (await draft(sessions, own)).json()["text"]
        await staff_moves(sessions, own, day, "17:00")
        stale = await send_notice(sessions, own, shown, patient_id)
        fresh = await draft_and_send(sessions, own)
    assert stale.status_code == 409 and "変わりました" in stale.json()["detail"]
    assert fresh.status_code == 200
    assert len(server.delivered) == 1 and "17:00〜18:00" in server.delivered[0]


# ─── 記録と、予約の返事 ───


@pytest.mark.asyncio
async def test_the_record_tells_who_and_which_slot_without_personal_data():
    async with clinic() as (sessions, ids), line_server():
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await staff_moves(sessions, own, day, "15:00")
        await draft_and_send(sessions, own)
        logs = await _notice_logs(sessions)
    assert [(row.operator, row.action, row.target_id) for row in logs] == [(OPERATOR, SENT, own)]
    assert logs[0].detail == {
        "status": "CONFIRMED",
        "start_time": _at(day, "15:00").isoformat(),
        "end_time": _at(day, "16:00").isoformat(),
        "practitioner_id": ids["tokita"],
        "practitioner_name": TOKITA,
        "patient_id": patient_id,
    }
    whole = json.dumps(logs[0].detail, ensure_ascii=False)
    assert uid not in whole and "記録" not in whole and "ご予約" not in whole


@pytest.mark.asyncio
async def test_a_trouble_in_the_record_does_not_turn_a_sent_notice_into_a_failure():
    """送れたあとに記録が書けなくても「送れませんでした」と言わない。押し直しても患者さんには1通だけ。"""
    async with clinic() as (sessions, ids), line_server() as server:
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(9), "13:00")

        async def broken(*_args, **_kwargs):
            raise RuntimeError("見本の不調")

        with patch("app.services.reservation_line_notice.log_action", new=broken):
            first = await draft_and_send(sessions, own)
        second = await draft_and_send(sessions, own)
    assert (first.status_code, second.status_code) == (200, 200)
    assert len(server.delivered) == 1


@pytest.mark.asyncio
async def test_reservations_tell_only_whether_the_patient_is_on_line():
    """予約の一覧・詳細・操作の返事に、LINE とつながっているかの真偽だけを足す。今の項目は残し、LINE の ID は出さない。"""
    async with clinic() as (sessions, ids), line_server():
        day = _day(9)
        uid, linked = await _patient(sessions)
        async with sessions() as db:
            other = Patient(name="見本 次郎")
            db.add(other)
            await db.commit()
        on_line = await _book(sessions, linked, ids["tokita"], day, "13:00")
        off_line = await _book(sessions, other.id, ids["tokita"], day, "15:00")
        await _book(sessions, None, ids["tokita"], day, "17:00")
        listed = await _call(sessions, "GET", f"/api/reservations/?start_date={day}&end_date={day}")
        one = await _call(sessions, "GET", f"/api/reservations/{on_line}")
        begin = _at(day, "10:00")
        moved = await _call(sessions, "POST", f"/api/reservations/{on_line}/reschedule", {
            "new_start_time": begin.isoformat(), "new_end_time": (begin + timedelta(hours=1)).isoformat(),
        })
    patients = {row["id"]: row["patient"] for row in listed.json()}
    assert len(patients) == 3
    assert patients[on_line] == {"id": linked, "name": "記録 太郎", "patient_number": None, "line_linked": True}
    assert patients[off_line]["line_linked"] is False
    assert one.json()["patient"]["line_linked"] is True and moved.json()["patient"]["line_linked"] is True
    assert {"id", "name", "last_name", "first_name", "last_name_kana", "patient_number"} <= set(one.json()["patient"])
    assert uid not in listed.text + one.text + moved.text


@pytest.mark.asyncio
async def test_the_practitioner_name_is_the_same_as_in_the_line_replies():
    """担当は、LINE の返事と同じく施術者の名前をそのまま出す（席を外した施術者でも空にしない）。"""
    async with clinic() as (sessions, ids), line_server():
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["ueda"], _day(9), "13:00")
        async with sessions() as db:
            (await db.get(Practitioner, ids["ueda"])).is_active = False
            await db.commit()
        text = (await draft(sessions, own)).json()["text"]
    assert f"担当: {UEDA}" in text


# ─── 送ったあとの会話 ───


async def _tell(sessions, reservation_id: int) -> str:
    async with line_server() as server:
        answer = await draft_and_send(sessions, reservation_id)
    assert answer.status_code == 200, answer.text
    return server.delivered[0]


async def _slot(sessions, reservation_id: int) -> tuple:
    row = await _reservation(sessions, reservation_id)
    return row.start_time, row.end_time, row.practitioner_id, row.status


NO = {"intent": "other", "polarity": "negative", "has_reservation_intent": False}
CHANGE = {"intent": "change", "has_reservation_intent": True}
REPLIES = {"yes": ("はい", YES), "no": ("その時間は無理です", NO), "change": ("変更したいです", CHANGE)}


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", list(REPLIES))
async def test_a_reply_to_the_notice_never_moves_the_reservation_by_itself(reply):
    """会話が無いところへ知らせが届き、患者さんが返事をした：予約は動かさず、増やさない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        async with line_server():
            await staff_moves(sessions, own, day, "15:00")
        await _tell(sessions, own)
        before = await _slot(sessions, own)
        text, parse = REPLIES[reply]
        world = await deliver(sessions, event(uid, "text", text), rollout="all", parse=parse)
        after, rows = await _slot(sessions, own), await _rows(sessions, Reservation)
        mode = (await _saved_state(sessions, uid))[0]
    assert after == before and len(rows) == 1, world.text
    if reply == "change":  # 今ある変更の道に入る：その予約の、どこを変えるかを聞く
        assert "変更" in world.text and mode and mode.startswith("autopilot_change"), (mode, world.text)


async def _ask_change(sessions, uid: str, day) -> None:
    """「16時に変更したいです」→ 16:00 への変更の確認まで進める。"""
    world = await deliver(
        sessions,
        event(uid, "text", "16時に変更したいです"),
        rollout="all",
        parse={**CHANGE, "date": day.isoformat(), "time": "16:00"},
    )
    assert (await _saved_state(sessions, uid))[0] == "autopilot_change_confirm", world.text


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", list(REPLIES))
async def test_an_old_change_question_does_not_bring_back_the_slot_before_the_notice(reply):
    """16:00 への変更の確認を出したまま、スタッフが 13:00 → 18:00 に動かして知らせた。
    「はい」でも、動かす前の内容（13:00）にも、見せ直していない 16:00 にもならない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _ask_change(sessions, uid, day)
        async with line_server():
            await staff_moves(sessions, own, day, "18:00")
        await _tell(sessions, own)
        before = await _slot(sessions, own)
        text, parse = REPLIES[reply]
        world = await deliver(sessions, event(uid, "text", text), rollout="all", parse=parse)
        after, rows = await _slot(sessions, own), await _rows(sessions, Reservation)
    assert after == before == (_at(day, "18:00"), _at(day, "19:00"), ids["tokita"], "CONFIRMED"), world.text
    assert len(rows) == 1
    if reply == "yes":
        assert "18:00" in world.text and "変わっております" in world.text, world.text


@pytest.mark.asyncio
async def test_saying_change_after_the_notice_and_then_yes_shows_the_moved_slot_first():
    """上の続き：「変更したいです」のあとの「はい」でも、動いたあとの 18:00 を見せるまでは動かさない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _ask_change(sessions, uid, day)
        async with line_server():
            await staff_moves(sessions, own, day, "18:00")
        await _tell(sessions, own)
        await deliver(sessions, event(uid, "text", "変更したいです"), rollout="all", parse=CHANGE)
        world = await deliver(sessions, event(uid, "text", "はい"), rollout="all", parse=YES)
        after = await _slot(sessions, own)
    assert after == (_at(day, "18:00"), _at(day, "19:00"), ids["tokita"], "CONFIRMED"), world.text
    assert "18:00" in world.text and "変わっております" in world.text, world.text


@pytest.mark.asyncio
async def test_an_old_change_button_pressed_after_a_cancel_notice_does_not_revive_the_reservation():
    """変更の確認を出したまま、スタッフが取り消して知らせた：前の［はい］を押しても予約は生き返らない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        world = await deliver(
            sessions, event(uid, "text", "16時に変更したいです"), rollout="all",
            parse={**CHANGE, "date": day.isoformat(), "time": "16:00"},
        )
        yes = next(b["data"] for b in _buttons(world.sent) if b.get("label") == "はい")
        async with line_server():
            await staff_cancels(sessions, own)
        await _tell(sessions, own)
        answered = await deliver(sessions, event(uid, "button", yes), rollout="all")
        after, rows = await _slot(sessions, own), await _rows(sessions, Reservation)
    assert after == (_at(day, "13:00"), _at(day, "14:00"), ids["tokita"], "CANCELLED"), answered.text
    assert len(rows) == 1 and "変更しました" not in answered.text, answered.text


@pytest.mark.asyncio
async def test_a_yes_to_the_notice_does_not_cancel_a_moved_reservation():
    """取消の確認を出したまま、スタッフが 13:00 → 15:00 に動かして知らせた：「はい」で、見せていない 15:00 を取り消さない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        asked = await deliver(
            sessions, event(uid, "text", "キャンセルしたいです"), rollout="all",
            parse={"intent": "cancel", "has_reservation_intent": True},
        )
        assert (await _saved_state(sessions, uid))[0] == "autopilot_cancel_confirm", asked.text
        async with line_server():
            await staff_moves(sessions, own, day, "15:00")
        await _tell(sessions, own)
        world = await deliver(sessions, event(uid, "text", "はい"), rollout="all", parse=YES)
        after = await _slot(sessions, own)
    assert after == (_at(day, "15:00"), _at(day, "16:00"), ids["tokita"], "CONFIRMED"), world.text
    assert "15:00" in world.text and "変わっております" in world.text, world.text


@pytest.mark.asyncio
async def test_sending_a_notice_leaves_the_conversation_as_it_is():
    """スタッフが送る知らせは、患者さんとの途中の会話（下書き・確認）を進めも消しもしない。
    足すのは、知らせが間に入った印だけ（次の「はい」が、どちらへの返事か分からないため）。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        await _ask_change(sessions, uid, day)
        before = await _saved_state(sessions, uid)
        await _tell(sessions, own)
        after = await _saved_state(sessions, uid)
    mode, context = after
    assert context.pop("staff_notice_sent") is True
    assert (mode, context) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("wish", ["cancel", "change"])
@pytest.mark.parametrize("moved_first", [False, True])
async def test_a_yes_to_the_notice_is_not_taken_as_a_yes_to_the_question_before_it(wish, moved_first):
    """確認（取り消し・変更）を出したまま、スタッフが知らせを送った。患者さんの「はい」は知らせへの返事かもしれないので
    動かさず、同じ確認をもう一度出す。その次の「はい」で初めて動かす。
    moved_first：動かした予約そのものを確認している（確認に出した日時は、動かしたあとのもの）。"""
    async with clinic() as (sessions, ids):
        day, other_day = _day(9), _day(10)
        uid, patient_id = await _patient(sessions)
        asked = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        told = asked if moved_first else await _book(sessions, patient_id, ids["tokita"], other_day, "13:00")
        if moved_first:
            async with line_server():
                await staff_moves(sessions, told, day, "15:00")
        said, parse = {
            "cancel": ("予約をキャンセルしたいです", {"intent": "cancel", "has_reservation_intent": False}),
            "change": ("17時に変更したいです", {**CHANGE, "date": day.isoformat(), "time": "17:00"}),
        }[wish]
        world = await deliver(sessions, event(uid, "text", said), rollout="all", parse=parse)
        if not moved_first:
            assert "1" in world.text, world.text
            world = await deliver(sessions, event(uid, "text", "1番"), rollout="all", parse={"intent": "other"})
            if (await _saved_state(sessions, uid))[0] != f"autopilot_{wish}_confirm":
                world = await deliver(sessions, event(uid, "text", said), rollout="all", parse=parse)
        assert (await _saved_state(sessions, uid))[0] == f"autopilot_{wish}_confirm", world.text
        question = world.sent
        if not moved_first:
            async with line_server():
                await staff_moves(sessions, told, other_day, "15:00")
        await _tell(sessions, told)
        before = [await _slot(sessions, one) for one in {asked, told}]
        first = await deliver(sessions, event(uid, "text", "はい"), rollout="all", parse=YES)
        kept = [await _slot(sessions, one) for one in {asked, told}]
        mode = (await _saved_state(sessions, uid))[0]
        assert kept == before, first.text
        assert mode == f"autopilot_{wish}_confirm" and "まだ承っておりません" in first.text, (mode, first.text)
        assert _buttons(first.sent) == _buttons(question), first.text
        second = await deliver(sessions, event(uid, "text", "はい"), rollout="all", parse=YES)
        after = await _slot(sessions, asked)
        rows = await _rows(sessions, Reservation)
    assert after[3] != "CONFIRMED" or after != before[0] or len(rows) > (1 if moved_first else 2), second.text
