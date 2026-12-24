"""ホットペッパーに押さえてあった枠を、スタッフに空けてもらう知らせ（正解の一覧 N1・F4、正誤表 CD68）。

RPA は枠を押さえるだけで、空けるのは手作業。LINE で取り消し・変更があっても、院の人が見ていなければ
ホットペッパー側の枠は埋まったまま残る。

- LINE で取り消された：知らせを1件作る（notify_slot_to_free）
- RPA が押さえている最中に LINE で取り消され、あとから「押さえた」の報告が来た：そのとき1件作る（notify_slot_held_after_line_cancel）
- LINE で動いた：今ある「予約の変更」の知らせの文に1行足す（呼ぶ側が held_slot を使って書く）
- RPA が押さえている最中に LINE で動かされ、あとから「押さえた」の報告が来た：そのとき、動かす前の枠の知らせを1件作る
  （note_line_move_before_hold で残し、notify_slot_held_after_line_move で知らせる）

どの知らせも、その枠にもう別の予約が入っていれば出さない（used_by_another・正誤表 CD120）。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import exists, func, insert, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditLog
from app.models.practitioner import Practitioner
from app.models.reservation import Reservation
from app.services.conflict_detector import ACTIVE_STATUSES
from app.services.notification_service import create_notification
from app.services.replaced_reservation import living_replacements
from app.utils.datetime_jst import JST

FREE_THE_SLOT = "ホットペッパーの枠を空けてください"
_WEEKDAYS = "月火水木金土日"
# 操作の記録（audit_logs）：まだ押さえていないうちに LINE で取り消された。スタッフの知らせは［完了］で消えるので、
# LINE の取消だったことの根拠にしない（Claude Code が決めたこと）
_CANCELLED_BEFORE_HOLD = "LINE_CANCEL_BEFORE_HOTPEPPER_HOLD"
# 同じく操作の記録：まだ押さえていないうちに LINE で動かされた（detail＝動かす前の枠）／その枠を空ける知らせを出した
_MOVED_BEFORE_HOLD = "LINE_MOVE_BEFORE_HOTPEPPER_HOLD"
_ASKED_AFTER_MOVE = "HOTPEPPER_RELEASE_AFTER_LINE_MOVE"


async def held_slot(db: AsyncSession, reservation_id: int) -> str | None:
    """ホットペッパー側に押さえ済みの枠を「12/25(金) 15:00-16:00 担当の名前」で返す。空ける枠が無ければ None。

    押さえ済みの印は予約を動かすと外れるので、取り消す・動かす前に読む。
    """
    await _wait_for_the_other_side(db, reservation_id)
    return await _slot(db, reservation_id, Reservation.hotpepper_synced.is_(True), Reservation.status != "CANCELLED")


async def _wait_for_the_other_side(db: AsyncSession, reservation_id: int) -> None:
    """予約の行を確定まで押さえる。取消と「押さえた」の報告が同時でも、あとの方が先の方の結果を見てから決める。"""
    await db.execute(select(Reservation.id).where(Reservation.id == reservation_id).with_for_update(key_share=True))


async def _slot(db: AsyncSession, reservation_id: int, *conditions) -> str | None:
    """条件に合う予約の枠の文。ホットペッパーから来た予約は、あちらの予約そのもの（こちらが押さえた枠ではない）なので数えない。"""
    row = (
        await db.execute(
            select(Reservation.start_time, Reservation.end_time, Practitioner.name)
            .join(Practitioner, Practitioner.id == Reservation.practitioner_id)
            .where(Reservation.id == reservation_id, Reservation.channel != "HOTPEPPER", *conditions)
        )
    ).first()
    return _slot_text(row.start_time, row.end_time, row.name) if row else None


def _slot_text(start_time: datetime, end_time: datetime, practitioner_name: str) -> str:
    start, end = start_time.astimezone(JST), end_time.astimezone(JST)
    return f"{start.month}/{start.day}({_WEEKDAYS[start.weekday()]}) {start:%H:%M}-{end:%H:%M} {practitioner_name}"


async def notify_slot_to_free(db: AsyncSession, reservation_id: int, slot: str | None) -> None:
    """LINE で取り消された予約の枠（取り消す前に held_slot で読んだもの）を空ける知らせ。取消と同じ commit に入れる。

    まだ押さえていなければ知らせず、RPA がちょうど押さえている最中だったときのために、操作の記録にだけ残す。
    """
    if slot:
        if not await _own_slot_used_by_another(db, reservation_id):
            await _ask_to_free(db, reservation_id, slot)
        return
    # 押さえ済みの印があるのは、もう知らせた取消のやり直し（返事が送れなかったときなど）。残すと2件目の知らせになる
    before_hold = select(literal("LINE"), literal(_CANCELLED_BEFORE_HOLD), Reservation.id).where(
        Reservation.id == reservation_id,
        Reservation.channel != "HOTPEPPER",
        Reservation.hotpepper_synced.is_not(True),
    )
    await db.execute(insert(AuditLog).from_select(["operator", "action", "target_id"], before_hold))


async def notify_slot_held_after_line_cancel(db: AsyncSession, reservation_id: int) -> None:
    """RPA の「押さえた」の報告が、LINE で取り消されたあとに来たとき、枠を空ける知らせを1件作る（CD81）。

    押さえ済みの印を付ける前に、同じ取引で呼ぶ。RPA の1回目の報告のときだけなので、同じ報告がくり返し来ても増えない。
    """
    await _wait_for_the_other_side(db, reservation_id)
    slot = await _slot(
        db,
        reservation_id,
        Reservation.status == "CANCELLED",
        func.coalesce(Reservation.synced_by, "") != "rpa",
        exists().where(AuditLog.target_id == reservation_id, AuditLog.action == _CANCELLED_BEFORE_HOLD),
    )
    if slot and not await _own_slot_used_by_another(db, reservation_id):
        await _ask_to_free(db, reservation_id, slot)


async def note_line_move_before_hold(db: AsyncSession, reservation: Reservation) -> None:
    """LINE で動かす予約の、まだ押さえていない元の枠を操作の記録に残す。動かす前（held_slot が None のとき）に、同じ取引で呼ぶ。

    RPA がちょうど押さえている最中だったときに、どの回の報告がどの枠のことかを後から分かるようにする。
    """
    if reservation.channel == "HOTPEPPER":  # あちらの予約そのもの（こちらが押さえる枠ではない）
        return
    name = await db.scalar(select(Practitioner.name).where(Practitioner.id == reservation.practitioner_id))
    detail = {
        "sync_round": reservation.hotpepper_sync_round or 1,
        "start_time": reservation.start_time.astimezone(JST).isoformat(),
        "end_time": reservation.end_time.astimezone(JST).isoformat(),
        "practitioner_id": reservation.practitioner_id,
        "practitioner_name": name,
    }
    db.add(AuditLog(operator="LINE", action=_MOVED_BEFORE_HOLD, target_id=reservation.id, detail=detail))


async def notify_slot_held_after_line_move(db: AsyncSession, reservation: Reservation, reported_round: int) -> bool:
    """RPA の「押さえた」の報告が、LINE で動かされたあとに来た（古い回の報告）とき、動かす前の枠を空ける知らせを1件作る。

    Claude Code が決めたこと（根拠は N1・F4＝古い枠を空けるのは手作業。取消の CD81 と同じ理由）。同じ回は1回だけ知らせる
    （知らせは［完了］で消えるので、知らせたことも操作の記録に残す）。予約の行を鍵つきで読んだ取引の中で呼び、
    True（知らせを作った）なら呼ぶ側が確定する。
    """
    rows = await db.execute(
        select(AuditLog.action, AuditLog.detail).where(
            AuditLog.target_id == reservation.id, AuditLog.action.in_((_MOVED_BEFORE_HOLD, _ASKED_AFTER_MOVE))
        )
    )
    noted = {row.action: row.detail for row in rows if row.detail["sync_round"] == reported_round}
    old = noted.get(_MOVED_BEFORE_HOLD)
    if old is None or _ASKED_AFTER_MOVE in noted:
        return False
    start_time = datetime.fromisoformat(old["start_time"])
    # スタッフが作り直した予約（担当の振替・変更の承認）は番号が変わる。いま生きている方の枠で見る
    replaced = await living_replacements(db, [reservation.id])
    living = await db.get(Reservation, replaced[reservation.id]) if replaced else reservation
    if living.status != "CANCELLED" and (living.start_time, living.practitioner_id) == (start_time, old["practitioner_id"]):
        return False  # 元の枠へ戻っている。押さえた枠は、今の予約の枠
    end_time = datetime.fromisoformat(old["end_time"])
    if await used_by_another(db, {reservation.id, living.id}, old["practitioner_id"], start_time, end_time):
        return False
    slot = _slot_text(start_time, end_time, old["practitioner_name"])
    await _ask_to_free(db, reservation.id, slot)
    db.add(AuditLog(operator="RPA", action=_ASKED_AFTER_MOVE, target_id=reservation.id, detail=old))
    return True


async def used_by_another(
    db: AsyncSession, own_ids: set[int], practitioner_id: int, start_time: datetime, end_time: datetime
) -> bool:
    """この枠に、もう別の予約が入っているか。入っていれば、押さえたままの方が正しい。

    空けると、院の予約が入っている時間がホットペッパーで空きに見える（Claude Code が決めたこと・CD120。根拠は N1）。
    """
    found = await db.scalar(
        select(Reservation.id)
        .where(
            Reservation.id.not_in(own_ids),
            Reservation.practitioner_id == practitioner_id,
            Reservation.status.in_(ACTIVE_STATUSES),
            Reservation.start_time < end_time,
            Reservation.end_time > start_time,
        )
        .limit(1)
    )
    return found is not None


async def _own_slot_used_by_another(db: AsyncSession, reservation_id: int) -> bool:
    own = await db.execute(
        select(Reservation.practitioner_id, Reservation.start_time, Reservation.end_time).where(
            Reservation.id == reservation_id
        )
    )
    return await used_by_another(db, {reservation_id}, *own.one())


async def _ask_to_free(db: AsyncSession, reservation_id: int, slot: str) -> None:
    await create_notification(db, "hotpepper_release_slot", f"{slot}\n{FREE_THE_SLOT}", reservation_id)
