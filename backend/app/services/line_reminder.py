"""予約の前の日の17時ごろに、LINE自動予約の患者さんへ自動で送るリマインド（正解 N3・N4）。

- 送る相手は、自動予約が有効で、返事を止めていない（A12）、画面のチェックが入っている患者さん。明日の確定した予約なら、
  LINE・電話・ホットペッパーのどれで入ったものでも送る
- 送らない予約：院の休診日・担当の休みの日の予約、申請中のもの、きょうの16時以降に入ったもの（確定の返事を受け取ったばかり）
- 文は決まった文に、いまの予約の事実だけを入れる（AI は使わない）。患者さんの名前は入れない

17:00〜17:50 のあいだ10分おきに確かめ、まだ送れていない分だけを送る（hold_expiration.py）。同じ予約・同じ来院日には
1回だけにするため、［LINEで知らせる］（reservation_line_notice.py）と同じく、予約の行を押さえてから操作の記録を見る
（以上の決め方は Claude Code が決めたこと）。
"""
import logging
import uuid
from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database import async_session
from app.models.audit_log import AuditLog
from app.models.patient import Patient
from app.models.reservation import Reservation
from app.services import line_reply
from app.services.clinic_context import format_date_jp
from app.services.line_autopilot_stop import stopped_line_ids
from app.services.line_state import mark_staff_notice, set_context_value
from app.services.notification_service import create_notification
from app.services.schedule_service import is_practitioner_working
from app.utils.datetime_jst import JST, now_jst

logger = logging.getLogger(__name__)

REMINDED = "REMIND_BY_LINE"
REMINDED_KEY = "reminder_sent"  # 会話の覚え書き。どの来院日のリマインドを送ったか
_OPERATOR = "自動送信"

RUN_HOUR = 17
RUN_MINUTES = "0-50/10"
_LAST_RUN = time(17, 50)
_JUST_BOOKED_FROM = time(16, 0)


async def send_due_reminders(now: datetime | None = None) -> None:
    """明日の予約のリマインドのうち、まだ送れていない分を送る。最後の回でも送れなければ、スタッフの画面に1回知らせる。"""
    if not (settings.line_autopilot_enabled and settings.line_reminder_enabled):
        return
    now = (now or now_jst()).astimezone(JST)
    day = now.date() + timedelta(days=1)
    async with async_session() as db:
        reservations = (await db.execute(_due(day, now))).scalars().all()
        patient_ids = list(dict.fromkeys(reservation.patient_id for reservation in reservations))

    missed: list[str] = []
    for patient_id in patient_ids:
        try:
            missed += await _remind(patient_id, day, now)
        except Exception as error:  # 1人の不調で、ほかの患者さんの分を止めない
            logger.error("line_reminder_failed patient_id=%s err=%s", patient_id, type(error).__name__)

    if missed and now.time() >= _LAST_RUN:
        async with async_session() as db:
            await create_notification(
                db,
                "line_manual_mode",
                f"LINEの前日リマインドを送れませんでした。明日の {'、'.join(sorted(missed))} のご予約です。"
                "必要な方には、お電話などでお知らせください",
            )
            await db.commit()


def _due(day: date, now: datetime, patient_id: int | None = None):
    start = datetime.combine(day, time(0), tzinfo=JST)
    query = (
        select(Reservation)
        .join(Patient, Patient.id == Reservation.patient_id)
        .where(
            Reservation.status == "CONFIRMED",
            Reservation.start_time >= start,
            Reservation.start_time < start + timedelta(days=1),
            Reservation.created_at < datetime.combine(now.date(), _JUST_BOOKED_FROM, tzinfo=JST),
            Patient.line_id.is_not(None),
            Patient.line_autopilot_enabled.is_(True),
            Patient.line_reminder_enabled.is_(True),
        )
        .order_by(Reservation.start_time, Reservation.id)
    )
    return query if patient_id is None else query.where(Reservation.patient_id == patient_id)


async def _remind(patient_id: int, day: date, now: datetime) -> list[str]:
    """1人分を1通で送る。送れなかったら、その予約の時刻と担当を返す（患者さんの名前は入れない）。"""
    async with async_session() as db:
        reservations = [
            reservation
            for reservation in (
                await db.execute(
                    _due(day, now, patient_id)
                    .options(selectinload(Reservation.patient), selectinload(Reservation.practitioner))
                    .with_for_update(of=Reservation)
                )
            ).scalars()
            if (await is_practitioner_working(db, reservation.practitioner_id, day))[0]
        ]
        told = await _already_told(db, [reservation.id for reservation in reservations], day)
        reservations = [reservation for reservation in reservations if reservation.id not in told]
        if not reservations:
            return []
        line_id = reservations[0].patient.line_id
        if line_id in await stopped_line_ids(db, {line_id}):
            return []
        if await line_reply.is_friend(line_id) is False:
            return []  # 友だちから外れた・ブロックした人。届かないうえ、スタッフにできることも無い

        text = _reminder_text(reservations)
        # やり直しは同じ鍵になる。前の回の1通が実は届いていたとき、LINE の側で2通目を止めてくれる
        retry_key = uuid.uuid5(uuid.NAMESPACE_URL, f"line-reminder:{patient_id}:{day}:{line_id}:{text}")
        if not await line_reply.push_message(line_id, text, retry_key=str(retry_key)):
            return [f"{_local(r.start_time):%H:%M}（担当: {r.practitioner.name}）" for r in reservations]

        for reservation in reservations:
            detail = {"day": day.isoformat(), "start_time": _local(reservation.start_time).isoformat()}
            db.add(AuditLog(operator=_OPERATOR, action=REMINDED, target_id=reservation.id, detail=detail))
        await db.commit()  # 予約の行を放してから会話を触る（患者さんの受信は、会話→予約の順に押さえる）
        await _tell_conversation(db, line_id, day)
        return []


async def _already_told(db: AsyncSession, reservation_ids: list[int], day: date) -> set[int]:
    """この来院日のリマインドを、もう送った予約。別の日へ動いた予約は、新しい日の前の日にまた送る。"""
    rows = await db.execute(
        select(AuditLog).where(AuditLog.action == REMINDED, AuditLog.target_id.in_(reservation_ids))
    )
    return {row.target_id for row in rows.scalars() if (row.detail or {}).get("day") == day.isoformat()}


def _local(moment: datetime) -> datetime:
    return moment.astimezone(JST)


def _reminder_text(reservations: list[Reservation]) -> str:
    slots = []
    for reservation in reservations:
        start, end = _local(reservation.start_time), _local(reservation.end_time)
        minutes = int((end - start).total_seconds() // 60)
        slots.append(
            f"{format_date_jp(start.date())} {start:%H:%M}〜{end:%H:%M}"
            f"（{minutes}分・担当: {reservation.practitioner.name}）"
        )
    return "\n".join((
        "明日のご予約のお知らせです。",
        *slots,
        "ご来院をお待ちしております。",
        "ご都合が変わりましたら、このLINEでお知らせください。",
    ))


async def _tell_conversation(db: AsyncSession, line_id: str, day: date) -> None:
    """次に届く「はい」「よろしくお願いします」が、リマインドへの返事だと分かるようにする。"""
    try:
        await mark_staff_notice(db, line_id)
        await set_context_value(db, line_id, REMINDED_KEY, {"day": day.isoformat()})
        await db.commit()
    except Exception as error:
        logger.warning("line_reminder_conversation_mark_failed err=%s", type(error).__name__)
        await db.rollback()


def reminded_day(context: dict | None, today: date) -> date | None:
    """リマインドを送った来院日。その日が終わったら None（あとの「はい」は、いつもどおり読む）。"""
    sent = (context or {}).get(REMINDED_KEY)
    try:
        day = date.fromisoformat(sent["day"])
    except (KeyError, TypeError, ValueError):
        return None
    return day if day >= today else None
