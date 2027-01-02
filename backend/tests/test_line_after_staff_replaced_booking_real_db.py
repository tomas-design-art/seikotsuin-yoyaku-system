"""LINE の取消・変更の手続きの途中で、スタッフがその予約を別の予約に置き換えた（担当の振替・変更の承認）とき。

どちらの操作も「前の予約を取消・新しい予約を確定」にする。患者さんから見れば同じ予約が動いただけなので、
予約表でドラッグして同じ所へ動かしたとき（今の予約を伝えて確認し直す）と、返事も予約表も同じになる。
予約が生きているのに「キャンセルしました」と言わない（正解 H1：確認への「はい」で、ちゃんと取消が実行される）。

見るのは、患者さんに届いた文・予約表・会話の状態。本物の PostgreSQL と、本番と同じ受信箱を通す（受信箱を使わない
受け方は DirectInbox）。
"""
from __future__ import annotations

import functools
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import holidays
import pytest
from httpx._transports import default as httpx_transport

from app.api import line
from app.services import line_state
from app.services.conflict_detector import ACTIVE_STATUSES
from app.services.reservation_service import transition_status
from app.utils.datetime_jst import JST
from tests.test_booking_number_follows_real_db import _change_and_approve
from tests.test_hotpepper_line_overlap_real_db import NUMBER, _mail
from tests.test_line_change_cancel_real_db import UEDA, YES, _at, _book, _day, _patient, _reservation, _state, clinic
from tests.test_line_robust_real_db import (
    Inbox,
    _all,
    _ask_both,
    _ask_cancel,
    _ask_change,
    _data,
    _joined,
    _stamp,
)
from tests.test_reservation_line_notice_real_db import _call, _set, staff_cancels, staff_moves
from tests.test_same_slot_at_once_real_db import _another_patient, _doubled, _result, _transfer

DONE = "キャンセルしました"


# ─── 道具 ───


async def _replace(sessions, ids, how: str, reservation_id: int, day, start: str, later: str) -> int:
    """スタッフが予約を動かす。transfer＝担当だけ上田へ、approve＝時刻だけ later へ。生きている予約の番号を返す。

    *_by_drag は、予約表のドラッグで同じ所へ動かしたとき（予約の番号は変わらない）＝見本。
    """
    if how == "transfer":
        moved = await _transfer(sessions, reservation_id, ids["ueda"])
        assert isinstance(moved, dict), moved
        return moved["id"]
    if how == "approve":
        return await _change_and_approve(sessions, reservation_id, day, later)
    if how == "transfer_by_drag":
        await staff_moves(sessions, reservation_id, day, start, practitioner_id=ids["ueda"])
    else:
        await staff_moves(sessions, reservation_id, day, later)
    return reservation_id


async def _alive(sessions, patient_id: int) -> list[tuple]:
    return [
        (r.start_time.astimezone(JST).strftime("%m-%d %H:%M"), r.end_time - r.start_time, r.practitioner_id, r.status)
        for r in await _all(sessions, patient_id) if r.status in (*ACTIVE_STATUSES, "CHANGE_REQUESTED", "CANCEL_REQUESTED")
    ]


async def _yes_until_done(box: Inbox, uid: str, asked: list[dict], how: str, times: int = 3) -> list[str]:
    """［はい］（または「はい」の文字）を、取り消しが済むまで答える。返ってきた文を返す。"""
    told = []
    yes = _data(asked, "はい")
    for _ in range(times):
        sent = await (box.tap(uid, yes) if how == "button" else box.say(uid, "はい"))
        told.append(_joined(sent))
        if DONE in told[-1]:
            break
        yes = _data(sent, "はい")
    return told


class DirectInbox(Inbox):
    """受信箱に置かず、webhook の中でそのまま処理する受け方（settings.line_inbox_rollout="legacy"）。"""

    async def receive(self, *events: dict) -> int:
        self.waiting = list(events)
        return len(events)

    async def work(self, rounds: int = 1) -> None:
        async def webhook():
            request = type("Request", (), {"body": AsyncMock(return_value=json.dumps({"events": self.waiting}).encode())})()
            async with self.sessions() as db:
                assert (await line.line_webhook(request, db, None)) == {"status": "ok", "queued": 0}

        with (
            patch("app.api.line._verify_signature"),
            patch("app.api.line.settings.line_channel_access_token", "test-token"),
            patch("app.api.line.settings.line_inbox_rollout", "legacy"),
            patch("app.api.line.process_pending_line_events", new=webhook),
        ):
            await super().work(rounds)


# ─── 取消の確認を見ている間に、置き換わった ───


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["words", "button"])
@pytest.mark.parametrize("how", ["transfer", "approve"])
async def test_yes_to_a_cancel_cancels_the_living_booking(how, answer):
    """「キャンセルしました」と言うのは、生きている予約が無くなったときだけ。日時が変わっていたら、今の日時で聞き直してから。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        asked = await _ask_cancel(box, uid)
        await _replace(sessions, ids, how, own, day, "13:00", "18:00")
        told = await _yes_until_done(box, uid, asked, answer)
        alive = await _alive(sessions, patient_id)

    assert DONE in told[-1] and alive == [], (told, alive)
    assert len(told) <= 2, told
    if how == "approve":
        assert _stamp(day, "18:00") in told[0] and DONE not in told[0], told
        # 取り消したあとの文は、確定・変更と同じ並び（CD87）：「1/2(土) 18:00〜19:00（60分・担当…）」
        assert f"{day.month}/{day.day}(" in told[-1] and "18:00〜" in told[-1], told


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["transfer", "approve"])
async def test_it_is_the_same_when_the_message_is_handled_inside_the_webhook(how):
    """受信箱を使わない受け方でも同じ。続けて同じ文を送ると二重の受信として1回にまとめられるので、言い方を変えて答える。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = DirectInbox(sessions)
        await _ask_cancel(box, uid)
        await _replace(sessions, ids, how, own, day, "13:00", "18:00")
        told = [_joined(await box.say(uid, "はい"))]
        if how == "approve":
            assert _stamp(day, "18:00") in told[0] and DONE not in told[0], told
            told.append(_joined(await box.say(uid, "お願いします", YES)))
        alive = await _alive(sessions, patient_id)

    assert DONE in told[-1] and alive == [], (told, alive)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["transfer", "approve"])
@pytest.mark.parametrize("which", ["first", "second"])
async def test_cancelling_both_follows_the_replaced_booking(which, how):
    """「両方」の途中で、1件目（いま聞いている方）・2件目（待っている方）が置き換わった。どちらも残さず、同じ文をくり返さない。"""
    async with clinic() as (sessions, ids):
        day, other = sorted((_day(9), _day(12)))
        uid, patient_id = await _patient(sessions)
        booked = {
            "first": (await _book(sessions, patient_id, ids["tokita"], day, "13:00"), day),
            "second": (await _book(sessions, patient_id, ids["tokita"], other, "13:00"), other),
        }
        box = Inbox(sessions)
        await _ask_both(box, uid)
        await _replace(sessions, ids, how, *booked[which], "13:00", "18:00")
        told = []
        for _ in range(4):
            told.append(_joined(await box.say(uid, "はい")))
            if (await _state(sessions, uid))["mode"] == "idle":
                break
        alive = await _alive(sessions, patient_id)

    assert alive == [], (told, alive)
    assert len(told) == len(set(told)) <= 3, told


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["transfer", "approve"])
async def test_choosing_from_the_list_after_a_replacement(how):
    """「どちらのご予約ですか」の一覧を見ている間に、片方が置き換わった。「両方」で2件とも確認へ進む。"""
    async with clinic() as (sessions, ids):
        day, other = sorted((_day(9), _day(12)))
        uid, patient_id = await _patient(sessions)
        await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        own = await _book(sessions, patient_id, ids["tokita"], other, "13:00")
        box = Inbox(sessions)
        await box.say(uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        await _replace(sessions, ids, how, own, other, "13:00", "18:00")
        asked = _joined(await box.say(uid, "両方です", {"intent": "cancel"}))
        told = _joined(await box.say(uid, "はい"))
        alive = await _alive(sessions, patient_id)

    # 2件まとめて1回で確認する。置き換わった予約は、いまの時刻で見せる
    assert asked.count("からのご予約") == 2 and ("18:00" in asked) == (how == "approve"), asked
    assert alive == [], (told, alive)
    assert told.count("担当") == 2 and DONE in told, told


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [("transfer", "approve"), ("approve", "transfer")])
async def test_a_booking_replaced_twice_is_followed_to_the_living_one(first, second):
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        asked = await _ask_cancel(box, uid)
        middle = await _replace(sessions, ids, first, own, day, "13:00", "18:00")
        await _replace(sessions, ids, second, middle, day, "18:00", "18:00")
        told = await _yes_until_done(box, uid, asked, "words")
        alive = await _alive(sessions, patient_id)

    assert DONE in told[-1] and alive == [], (told, alive)
    assert _stamp(day, "18:00") in told[0] and DONE not in told[0], told


# ─── ［はい］を処理している最中に、置き換わった ───


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["transfer", "approve"])
async def test_a_replacement_while_the_yes_is_handled_is_not_told_as_cancelled(how):
    """予約を読んだあと・取り消す前に置き換わった。取り消したと言わず、次の「はい」で今の予約を取り消せる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        await _ask_cancel(box, uid)
        check = line.ensure_not_stopped

        async def staff_is_faster(db, line_user_id):
            await _replace(sessions, ids, how, own, day, "13:00", "18:00")
            await check(db, line_user_id)

        with patch("app.api.line.ensure_not_stopped", new=staff_is_faster):
            raced = _joined(await box.say(uid, "はい"))
        assert (await _reservation(sessions, own)).status == "CANCELLED"
        between = await _alive(sessions, patient_id)
        told = await _yes_until_done_by_words(box, uid)
        alive = await _alive(sessions, patient_id)

    assert raced and DONE not in raced, raced
    assert len(between) == 1
    assert DONE in told[-1] and alive == [], (told, alive)


async def _yes_until_done_by_words(box: Inbox, uid: str, times: int = 2) -> list[str]:
    told = []
    for _ in range(times):
        told.append(_joined(await box.say(uid, "はい")))
        if DONE in told[-1]:
            break
    return told


@pytest.mark.asyncio
async def test_the_staff_screen_cannot_cancel_through_the_replaced_booking():
    """置き換わった前の予約の［キャンセル承認］が古い画面から押されても、取り消したことにしない。ただの二度押しは今までどおり通る。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        _uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        new = await _replace(sessions, ids, "transfer", own, day, "13:00", "")
        through_old = await _call(sessions, "POST", f"/api/reservations/{own}/cancel-approve")
        await staff_cancels(sessions, new)
        twice = await _call(sessions, "POST", f"/api/reservations/{new}/cancel-approve")
        old_again = await _call(sessions, "POST", f"/api/reservations/{own}/cancel-approve")
        alive = await _alive(sessions, patient_id)

    assert through_old.status_code == 409 and "新しい予約" in through_old.json()["detail"], through_old.text
    assert (twice.status_code, old_again.status_code) == (200, 200)
    assert alive == []


# ─── 置き換えではないものを、たどらない ───


@pytest.mark.asyncio
@pytest.mark.parametrize("left", ["rejected", "hold", "other_patient", "longer_number"])
async def test_only_a_real_replacement_of_the_same_patient_is_followed(left):
    """却下された変更・申請のまま取り消された予約の確保・ほかの患者さんに付け替えた予約・番号の頭だけが同じ予約
    （予約#1 に対する #19）の代わりは、代わりの予約と見ない。
    前の予約は本当に取り消されているので「キャンセルしました」でよく、ほかの予約には触らない。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], day, "13:00")
        box = Inbox(sessions)
        asked = await _ask_cancel(box, uid)
        if left == "other_patient":
            new = await _replace(sessions, ids, "transfer", own, day, "13:00", "")
            await _set(sessions, new, patient_id=await _another_patient(sessions))
        elif left == "longer_number":
            new = await _book(sessions, patient_id, ids["tokita"], day, "18:00")
            await _set(sessions, new, notes=f"変更元: 予約#{own}9")
            await staff_cancels(sessions, own)
        else:
            body = {"new_start_time": _at(day, "18:00").isoformat(), "new_end_time": _at(day, "19:00").isoformat()}
            held = await _call(sessions, "POST", f"/api/reservations/{own}/change-request", body)
            new = held.json()["hold_reservation"]["id"]
            if left == "rejected":
                assert (await _call(sessions, "POST", f"/api/reservations/{own}/reject")).status_code == 200
            assert (await _call(sessions, "POST", f"/api/reservations/{own}/cancel-approve")).status_code == 200
        before = (await _reservation(sessions, new)).status
        told = _joined(await box.tap(uid, _data(asked, "はい")))
        after = (await _reservation(sessions, new)).status

    assert DONE in told, told
    assert before == after


# ─── 途中の手続きの続き方は、予約表でドラッグしたときと同じ（言い方40） ───

_CANCEL, _CHANGE, _IDLE = "cancel", "change", "idle"
_OTHER = {"intent": "other", "has_reservation_intent": False}
_NO = {**_OTHER, "polarity": "negative"}

# (途中の手続き, 言い方, AI の読み取り)。{later} は変更で頼む時刻
PHRASES = [
    (_CANCEL, "はい", YES),
    (_CANCEL, "お願いします", YES),
    (_CANCEL, "大丈夫です", _OTHER),
    (_CANCEL, "それでいいです", YES),
    (_CANCEL, "はい、お願いします🙇", YES),
    (_CANCEL, "ええ", YES),
    (_CANCEL, "OKです", YES),
    (_CANCEL, "キャンセルで", {"intent": "cancel"}),
    (_CANCEL, "はい、キャンセルしてください", {"intent": "cancel", "polarity": "affirmative"}),
    (_CANCEL, "その予約はキャンセルでお願いします", {"intent": "cancel"}),
    (_CANCEL, "いいえ", _NO),
    (_CANCEL, "やっぱりやめます", _NO),
    (_CANCEL, "キャンセルをやめます", _NO),
    (_CANCEL, "やっぱり行けそうです", _NO),
    (_CANCEL, "ちょっと待ってください", _OTHER),
    (_CANCEL, "どの予約のことですか？", _OTHER),
    (_CANCEL, "今の予約は何時ですか？", {"intent": "confirm"}),
    (_CANCEL, "担当は誰ですか？", {"intent": "question"}),
    (_CANCEL, "担当の人が変わったと聞きました", _OTHER),
    (_CANCEL, "キャンセルじゃなくて時間を変えたいです", {"intent": "change"}),
    (_CANCEL, "時間を変えられますか", {"intent": "change"}),
    (_CANCEL, "はい…でいいのかな", _OTHER),
    (_CANCEL, "ありがとうございます", _OTHER),
    (_CHANGE, "はい", YES),
    (_CHANGE, "お願いします", YES),
    (_CHANGE, "それで大丈夫です", YES),
    (_CHANGE, "いいえ", _NO),
    (_CHANGE, "やっぱりそのままで", _NO),
    (_CHANGE, "変更はやめます", _NO),
    (_CHANGE, "やっぱりキャンセルしたいです", {"intent": "cancel"}),
    (_CHANGE, "今の予約はどうなっていますか？", {"intent": "confirm"}),
    (_CHANGE, "担当は同じ人ですか？", {"intent": "question"}),
    (_CHANGE, "少し考えます", _OTHER),
    (_IDLE, "はい", YES),
    (_IDLE, "予約を確認したいです", {"intent": "confirm"}),
    (_IDLE, "予約をキャンセルしたいです", {"intent": "cancel"}),
    (_IDLE, "予約の時間を変えたいです", {"intent": "change"}),
    (_IDLE, "予約が消えていませんか？", {"intent": "confirm"}),
    (_IDLE, "担当を替えられたみたいですが大丈夫ですか", {"intent": "question"}),
    (_IDLE, "明日は行けません", {"intent": "cancel"}),
]


def _slots(count: int) -> list[tuple[date, str, str, str]]:
    """患者さんごとに、ほかの人と重ならない（日・今の時刻・スタッフが動かす先・変更で頼む時刻）。"""
    japan, slots, day = holidays.Japan(), [], (datetime.now(JST) + timedelta(days=9)).date()
    while len(slots) < count:
        if day not in japan:
            slots += [(day, "09:00", "10:00", "11:00"), (day, "13:00", "14:00", "15:00"), (day, "17:00", "18:00", "19:00")]
        day += timedelta(days=1)
    return slots[:count]


async def _conversations(flow: str, how: str) -> dict[str, tuple]:
    """この手続きの途中の言い方を1人ずつ流し、手続きが続いていれば「はい」を2回まで足す。
    言い方ごとに（届いた文・会話の状態・生きている予約）。"""
    results, phrases = {}, [(text, parse) for of, text, parse in PHRASES if of == flow]
    async with clinic() as (sessions, ids):
        box = Inbox(sessions)
        for (text, parse), (day, start, later, wanted) in zip(phrases, _slots(len(phrases)), strict=True):
            uid, patient_id = await _patient(sessions)
            own = await _book(sessions, patient_id, ids["tokita"], day, start)
            if flow == _CANCEL:
                await _ask_cancel(box, uid)
            elif flow == _CHANGE:
                await _ask_change(box, uid, own, day, wanted)
            await _replace(sessions, ids, how, own, day, start, later)
            steps = []
            for said, read in ((text, parse), ("はい", YES), ("はい", YES)):
                sent = _joined(await box.say(uid, said, read))
                alive = await _alive(sessions, patient_id)
                # 何もたずねていないときの「はい」にだけ、返事をしない（原則4・A37）
                assert sent or (flow, text) == (_IDLE, "はい"), f"返事が無い: {flow} {text} → {said}"
                assert DONE not in sent or alive == [], f"予約が残っているのに取り消したと言った: {flow} {text} {sent} {alive}"
                assert alive or DONE in _joined(box.delivered(uid)), f"言わずに取り消した: {flow} {text} {sent}"
                steps.append((said, sent, (await _state(sessions, uid))["mode"], alive))
                if steps[-1][2] == "idle":
                    break
            results[text] = tuple(steps)
        assert await _doubled(sessions) == []
    return results


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["transfer", "approve"])
@pytest.mark.parametrize("flow", [_CANCEL, _CHANGE, _IDLE])
async def test_every_way_of_answering_goes_on_like_after_a_drag(flow, how):
    # 返事のたびに証明書を読み直す分（1回0.3秒）を、1回にまとめる。送る所は偽物なので、確かめる中身は変わらない
    once = functools.cache(httpx_transport.create_ssl_context)
    with patch.object(httpx_transport, "create_ssl_context", new=once):
        replaced, dragged = await _conversations(flow, how), await _conversations(flow, f"{how}_by_drag")
    assert len(replaced) == len(dragged) > 0
    different = {said: (replaced[said], dragged[said]) for said in dragged if replaced[said] != dragged[said]}
    assert different == {}


# ─── 番号 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [None, "HP-old", "line:mihon"])
async def test_approving_keeps_the_hotpepper_number_the_hold_already_has(before):
    """押さえた枠と同じ日時のホットペッパーの予約が、承認の前に入った（取り込みが、押さえた枠に番号を付ける）。
    承認で番号を消さない・上書きしない：あとからの取消のメールが、その予約に当たる。"""
    async with clinic() as (sessions, ids):
        day = _day(9)
        made = await _mail(sessions, day, "10:00", number="HP-first", staff=UEDA)
        own = made["reservation_id"]
        await _set(sessions, own, source_ref=before, channel="LINE" if before == "line:mihon" else "PHONE")
        body = {"new_start_time": _at(day, "15:00").isoformat(), "new_end_time": _at(day, "16:00").isoformat()}
        held = await _call(sessions, "POST", f"/api/reservations/{own}/change-request", body)
        hold = held.json()["hold_reservation"]["id"]
        linked = await _mail(sessions, day, "15:00")
        assert linked.get("reservation_id") == hold, linked
        approved = await _call(sessions, "POST", f"/api/reservations/{own}/change-approve")
        assert approved.status_code == 200, approved.text
        numbered = (await _reservation(sessions, hold)).source_ref
        cancelled = await _mail(sessions, day, "15:00", event="cancelled")
        alive = [r.id for r in await _all(sessions) if r.status in ACTIVE_STATUSES]

    assert numbered == NUMBER
    assert cancelled["status"] == "cancelled" and alive == [], (cancelled, alive)


# ─── 箱の数え漏れを防ぐ ───


def test_every_box_that_holds_a_reservation_number_is_followed():
    """会話の下書きに予約の番号を入れる箱を line.py に足したら、付け替え（line_state）の一覧にも足す。"""
    source = Path(line.__file__).read_text(encoding="utf-8")
    used = set(re.findall(r'"(autopilot_\w*(?:reservation_id|reservation_ids|candidate_ids|change_queue))"', source))
    assert used == {*line_state.RESERVATION_NUMBER_KEYS, *line_state.RESERVATION_NUMBER_LIST_KEYS}
