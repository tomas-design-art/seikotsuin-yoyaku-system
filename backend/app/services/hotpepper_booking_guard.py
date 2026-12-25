"""ホットペッパーで取った予約は、LINE からは動かさず・消さず、案内だけをする
（正解の一覧 F14・G6、場面と言い方の正誤表 CD61・CD62・CD63）。

ホットペッパーの予約をこちらだけで消すと、ホットペッパー側には予約が残り、枠も空かない。
- どの予約が「ホットペッパーの予約」かは is_hotpepper_booking の1か所で決める。
- LINE が予約を書き換える所の手前には ensure_not_hotpepper（または同じ判定）を置く。確認を出したあとに、
  取り込みのメールで今ある予約へホットペッパーの予約番号が紐づくことがあるため。
"""
from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.reservation import Reservation
from app.services.clinic_context import format_date_jp
from app.services.clinic_faq import CLINIC_PHONE
from app.services.reply_plan import ReplyPlan
from app.utils.datetime_jst import JST

HOTPEPPER_CHANNEL = "HOTPEPPER"
# source_ref のうち、ホットペッパーの予約番号ではないもの：LINE から入れた予約（line:）と、見本のデータを作る道具（demo-・stg-）。
# 予約番号の形（英字と数字の並び）では見分けない。形が変わったときに、取り消してしまう側へ外れないため（Claude Code が決めたこと）
_OWN_SOURCE_PREFIXES = ("line:", "demo-", "stg-")
_GUIDE = f"ホットペッパーからのご予約のため、変更・キャンセルはホットペッパーかお電話でお願いいたします（{CLINIC_PHONE}）。"
_GUIDE_KEEP = ["ホットペッパーからのご予約", "変更・キャンセル", "ホットペッパーかお電話", CLINIC_PHONE]


class HotpepperBookingError(Exception):
    """LINE から動かそう・取り消そうとした予約が、ホットペッパーの予約だった。予約は書き換えていない。"""


def _is_hotpepper(channel: Any, source_ref: Any) -> bool:
    if channel == HOTPEPPER_CHANNEL:
        return True
    if not isinstance(source_ref, str) or not source_ref.strip():
        return False
    return not source_ref.strip().lower().startswith(_OWN_SOURCE_PREFIXES)


def is_hotpepper_booking(reservation: Reservation | None) -> bool:
    """ホットペッパーで取った予約か（CD61）。

    ホットペッパーから来た予約と、手で入れた予約にホットペッパーの予約番号が紐づいたもの。
    枠を押さえただけの印（hotpepper_synced）では決めない（LINE・電話の予約にも付くため）。
    """
    return _is_hotpepper(getattr(reservation, "channel", None), getattr(reservation, "source_ref", None))


async def ensure_not_hotpepper(db: AsyncSession, reservation_ids: Collection[int]) -> None:
    """LINE から予約を取り消す・書き換える直前の確かめ。1件でもホットペッパーの予約なら HotpepperBookingError。

    読み込み済みの値は使わず、今の値を読む。行を commit まで押さえるので「確かめたあと、書く前に紐づいた」は起きない。
    """
    rows = await db.execute(
        select(Reservation.id, Reservation.channel, Reservation.source_ref)
        .where(Reservation.id.in_(list(reservation_ids)))
        .order_by(Reservation.id)
        .with_for_update(key_share=True)
    )
    if any(_is_hotpepper(row.channel, row.source_ref) for row in rows.all()):
        raise HotpepperBookingError


def hotpepper_booking_guidance(reservations: Sequence[Reservation]) -> tuple[str, list[str]]:
    """案内の1行と、言い回しを整えても消してはいけない語。どの予約か（日付・曜日・時刻）を必ず入れる（F14）。"""
    stamps = []
    for reservation in reservations:
        start = reservation.start_time.astimezone(JST)
        stamps.append(f"{format_date_jp(start.date())} {start:%H:%M}")
    return f"{'、'.join(stamps)}のご予約は、{_GUIDE}", [*stamps, *_GUIDE_KEEP]


def hotpepper_guidance_plan(reservations: Sequence[Reservation], *, lead: Sequence[str] = ()) -> ReplyPlan:
    """案内だけの返事の骨格。lead は先に伝えること（遅刻の連絡へのお礼など）。"""
    line, keep = hotpepper_booking_guidance(reservations)
    return ReplyPlan(facts=[*lead, line], keep=keep)
