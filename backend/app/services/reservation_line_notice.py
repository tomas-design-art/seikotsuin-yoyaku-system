"""スタッフが動かした・取り消した予約を、［LINEで知らせる］を押したときだけ患者さんの LINE に送る（正解 N2・CD69・CD70）。

- 自動では送らない。下書き（line_notice_draft）を画面で見せ、［送る］が押されたら（send_line_notice）送る
- 文は決まった文に、いまの予約の事実だけを入れる（AI は使わない）。言い方と並びは LINE の返事（確定・変更・取消の完了の文）に
  そろえ、患者さんの名前は入れない
- 自動の返事を止めた人（A12）にも送れる。スタッフが自分で送るものだから（CD70）

同じ知らせを2回送らないために、新しい表は作らず、操作の記録（audit_logs）の「最後に送れた1件」と今の予約を比べる。
予約の行を押さえてから比べるので、二度押し・別の端末からの同時押しでも1通だけになる（Claude Code が決めたこと）。
"""
import logging
import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.audit_log import AuditLog
from app.models.reservation import Reservation
from app.services import line_reply
from app.services.audit_log_service import log_action
from app.services.clinic_context import format_date_jp
from app.services.line_state import mark_staff_notice
from app.utils.datetime_jst import JST, now_jst

logger = logging.getLogger(__name__)

SENT = "NOTIFY_BY_LINE"
NOT_SENT = "NOTIFY_BY_LINE_FAILED"
_EDITED = ("UPDATE_RESERVATION", "RESCHEDULE_RESERVATION")
_CHANGE_APPROVED = "CHANGE_APPROVE"

NOT_LINKED = "この予約の患者さんは、LINEとつながっていません。お電話でお知らせください"
REPLACED = "この予約は別の予約に変わっています。新しい予約からお知らせください"
NOT_SETTLED = "LINEで知らせられるのは、確定した予約と、取り消した予約だけです"
PAST = "時刻を過ぎた予約は、LINEで知らせられません"
ALREADY_SENT = "この内容は、すでにLINEで知らせてあります"
CONTENT_CHANGED = "予約の内容が変わりました。新しい文を確かめてから送ってください"
PATIENT_CHANGED = "予約の患者さんが変わりました。だれに送るかを確かめてから送ってください"
SEND_FAILED = "LINEで送れませんでした。お電話でお知らせください"


async def line_notice_draft(db: AsyncSession, reservation_id: int) -> dict:
    """送る文の下書き。まだ何も送らない。知らせられない予約なら、理由の文で断る。"""
    reservation, history = await _load(db, reservation_id)
    last = _last_sent(history)
    already = last if last is not None and last.detail == _facts(reservation) else None
    return {
        "text": _notice_text(reservation, history),
        "already_sent_at": already.timestamp.astimezone(JST) if already else None,
        "patient_id": reservation.patient_id,
        "patient_name": reservation.patient.name,
    }


async def send_line_notice(
    db: AsyncSession, reservation_id: int, shown_text: str, shown_patient_id: int, operator: str
) -> dict:
    """画面で見せた文を、見せた患者さんに送る。送るのは画面から来た文ではなく、今の予約から作り直した文
    （文か患者さんが違っていれば送らない。文に名前は入らないので、患者さんの付け替えは文では分からない）。"""
    reservation, history = await _load(db, reservation_id, lock=True)
    if reservation.patient_id != shown_patient_id:
        raise HTTPException(status_code=409, detail=PATIENT_CHANGED)
    facts, last = _facts(reservation), _last_sent(history)
    if last is not None and last.detail == facts:
        raise HTTPException(status_code=409, detail=ALREADY_SENT)
    text = _notice_text(reservation, history)
    if text != shown_text:
        raise HTTPException(status_code=409, detail=CONTENT_CHANGED)

    line_id = reservation.patient.line_id
    # 同じ知らせのやり直しは同じ鍵になる。前の1通が実は届いていたとき、LINE の側で2通目を止めてくれる
    retry_key = uuid.uuid5(
        uuid.NAMESPACE_URL, f"line-notice:{reservation_id}:{last.id if last else 0}:{line_id}:{text}"
    )
    # 友だちから外れた・ブロックした人への送信は、LINE が「受け取った」と答える。送る前に確かめる
    sent = await line_reply.is_friend(line_id) is not False and await line_reply.push_message(
        line_id, text, retry_key=str(retry_key)
    )
    await _record(db, operator, SENT if sent else NOT_SENT, reservation_id, facts)
    if not sent:
        # 502・504 は途中の中継に本文を差し替えられることがあるので使わない（Claude Code が決めたこと）
        raise HTTPException(status_code=424, detail=SEND_FAILED)
    await _tell_conversation(db, line_id)
    return {"sent_at": now_jst()}


async def _load(db: AsyncSession, reservation_id: int, *, lock: bool = False) -> tuple[Reservation, list[AuditLog]]:
    """予約と、その予約の操作の記録（古い順）。知らせられない予約ならここで断る。"""
    query = (
        select(Reservation)
        .where(Reservation.id == reservation_id)
        .options(selectinload(Reservation.patient), selectinload(Reservation.practitioner))
    )
    if lock:
        query = query.with_for_update(of=Reservation)
    reservation = (await db.execute(query)).scalar_one_or_none()
    if reservation is None:
        raise HTTPException(status_code=404, detail="予約が見つかりません")
    history = list(
        (
            await db.execute(
                select(AuditLog)
                .where(AuditLog.target_id == reservation_id, AuditLog.action.in_((SENT, _CHANGE_APPROVED, *_EDITED)))
                .order_by(AuditLog.id)
            )
        ).scalars()
    )
    refusal = _refusal(reservation, history)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)
    return reservation, history


def _refusal(reservation: Reservation, history: list[AuditLog]) -> str | None:
    if reservation.patient is None or not reservation.patient.line_linked:
        return NOT_LINKED
    if reservation.status not in ("CONFIRMED", "CANCELLED"):
        return NOT_SETTLED
    if reservation.status == "CANCELLED" and _was_replaced(reservation, history):
        return REPLACED
    if reservation.start_time <= now_jst():
        return PAST
    return None


def _was_replaced(reservation: Reservation, history: list[AuditLog]) -> bool:
    """変更の承認・担当の振替で、新しい予約に置き換わった前の予約か。「キャンセルしました」と知らせると事実と違う。"""
    notes = reservation.notes or ""
    # 振替の先の予約には、前の予約の備考が印ごと写る（practitioner_schedules.py）。自分も振り替えられたときだけ、印が1つ多い
    transferred = notes.count("[振替] →") > notes.count("[振替元: 予約#")
    return transferred or any(row.action == _CHANGE_APPROVED for row in history)


def _was_changed(reservation: Reservation, history: list[AuditLog]) -> bool:
    """日時・分数・担当を変えた跡があるか。見落としても、文が「変更しました」から「お知らせします」になるだけで、
    予約の事実は同じ（変えていないのに「変更しました」とは言わない側に倒す・Claude Code が決めたこと）。"""
    if (reservation.hotpepper_sync_round or 1) > 1:  # 開始・担当が変わるたびに増える（models/reservation.py）
        return True
    if any(mark in (reservation.notes or "") for mark in ("変更元: 予約#", "[振替元: 予約#")):
        return True
    for row in history:
        if row.action in _EDITED and row.detail:
            before, after = row.detail.get("before") or {}, row.detail.get("after") or {}
            if any(before.get(key) != after.get(key) for key in ("start_time", "end_time", "practitioner_name")):
                return True
    return False


def _notice_text(reservation: Reservation, history: list[AuditLog]) -> str:
    start, end = reservation.start_time.astimezone(JST), reservation.end_time.astimezone(JST)
    minutes = int((end - start).total_seconds() // 60)
    slot = (
        f"{format_date_jp(start.date())} {start:%H:%M}〜{end:%H:%M}"
        f"（{minutes}分・担当: {reservation.practitioner.name}）"
    )
    if reservation.status == "CANCELLED":
        return f"{slot}のご予約をキャンセルしました。"
    head = "ご予約を変更しました。" if _was_changed(reservation, history) else "ご予約の内容をお知らせします。"
    return f"{head}\n{slot}\nご来院をお待ちしております。"


def _facts(reservation: Reservation) -> dict:
    """同じ知らせかを比べ、操作の記録に残すもの。患者さんの名前・LINE の ID・本文は残さない。"""
    return {
        "status": reservation.status,
        "start_time": reservation.start_time.astimezone(JST).isoformat(),
        "end_time": reservation.end_time.astimezone(JST).isoformat(),
        "practitioner_id": reservation.practitioner_id,
        "practitioner_name": reservation.practitioner.name,
        "patient_id": reservation.patient_id,
    }


def _last_sent(history: list[AuditLog]) -> AuditLog | None:
    """最後に送れた1件。これとだけ比べるので、動かして元に戻したときも、また知らせられる。"""
    return next((row for row in reversed(history) if row.action == SENT), None)


async def _tell_conversation(db: AsyncSession, line_id: str) -> None:
    """自動の会話に、知らせが間に入ったことを残す。予約の行を放したあと（記録のあと）に呼ぶ。
    患者さんの受信は会話→予約の順に行を押さえるので、予約を押さえたまま会話を触ると互いに待ち合う。"""
    try:
        await mark_staff_notice(db, line_id)
        await db.commit()
    except Exception as error:
        logger.warning("line_notice_conversation_mark_failed err=%s", error)
        await db.rollback()


async def _record(db: AsyncSession, operator: str, action: str, reservation_id: int, facts: dict) -> None:
    """操作の記録に残す（残せたら予約の行も放れる）。記録の不調で、送れたものを「送れなかった」とは言わない。"""
    try:
        await log_action(db, operator=operator, action=action, target_id=reservation_id, detail=facts)
    except Exception as error:
        logger.warning("line_notice_record_failed action=%s reservation_id=%s err=%s", action, reservation_id, error)
        await db.rollback()
