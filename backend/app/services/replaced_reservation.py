"""別の予約に置き換わった予約（担当の振替・変更の承認）から、いま生きている予約を探す。

どちらの操作も「前の予約を取消・新しい予約を確定」にする。取消の状態だけを見ると、本当に取り消された予約と区別が
付かず、LINE の［はい］に「キャンセルしました」と答えて、新しい予約が残る。

どの予約の代わりかは、新しい予約の備考に書いてある（practitioner_schedules.py の「振替元: 予約#番号」・
reservation_service.py の「変更元: 予約#番号」）。新しい表・列は作らない（Claude Code が決めたこと）。
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.reservation import Reservation

# 代わりの予約にならなかったもの：まだ承認されていない確保・期限切れの確保・却下
_NEVER_TOOK_OVER = ("HOLD", "EXPIRED", "REJECTED")


async def living_replacements(db: AsyncSession, reservation_ids: Iterable[int]) -> dict[int, int]:
    """渡した番号のうち、置き換わって取消になったもの → いま生きている予約の番号。置き換わりが続いていれば、最後までたどる。

    患者さんが同じものだけ（スタッフが別の患者さんに付け替えた予約は、もうその人の予約ではない）。
    本当に取り消された予約・代わりの予約も取り消された予約は入れない。
    """
    ids = set(reservation_ids)
    if not ids:
        return {}
    ended = await db.execute(
        select(Reservation.id, Reservation.patient_id).where(Reservation.id.in_(ids), Reservation.status == "CANCELLED")
    )
    found = {}
    for old_id, patient_id in ended.all():
        newest = await _took_over(db, old_id, patient_id)
        while newest is not None and newest.status == "CANCELLED":
            newest = await _took_over(db, newest.id, patient_id)
        if newest is not None:
            found[old_id] = newest.id
    return found


async def _took_over(db: AsyncSession, reservation_id: int, patient_id: int | None):
    """この予約の代わりに作られた予約（番号と状態）。必ず元より新しい番号なので、たどっても輪にならない。"""
    result = await db.execute(
        select(Reservation.id, Reservation.status)
        .where(
            Reservation.id > reservation_id,
            Reservation.patient_id.is_not_distinct_from(patient_id),
            Reservation.status.not_in(_NEVER_TOOK_OVER),
            Reservation.notes.regexp_match(rf"(振替元|変更元): 予約#{reservation_id}(\D|$)"),
        )
        .order_by(Reservation.id.desc())
        .limit(1)
    )
    return result.first()
