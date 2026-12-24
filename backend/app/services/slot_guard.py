"""予約の枠の鍵：同じ担当・同じ患者さんの枠を、調べてから書き終わるまで1つの処理だけに触らせる。

重なりを調べたあと・書く前に別の処理が書くと、2件とも入ってしまう。予約を足す道と、時間・担当・患者さんを
変える道は、すべてここで鍵を取ってから、重なりを調べて書く（CD29・D9：「埋まった」と言うのは本当に埋まったときだけ）。

決まり（Claude Code が決めたこと）：
- 鍵はトランザクションの間だけ（patient_match と同じ仕組み）。確定か取り消しで放れる。
- 鍵の番号は2つ組（種類, id）。患者さんの照合・LINE の受信箱の鍵は1つの番号なので、ぶつからない。
- 取る順：担当（id の小さい順）→ 患者さんの照合の鍵 → 患者番号の採番の鍵 → 患者さん（id の小さい順）→ 予約の行。
  この順を守れば、担当を入れ替える変更どうしでも行き詰まらない。
  患者さんに結びつく行（シリーズなど）も、鍵のあとに書く（先に書くと、患者さんの行を書く取り込みと待ち合う）。
- 鍵を持っている間に、外（Gemini・LINE・メール）を呼ばない。待たされるのはスタッフの画面。
- 同じ患者さんの重なりを見ない道（ホットペッパーなど）も、患者さんの鍵を取る。取らないと、見る側の道が見落とす。
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager

from sqlalchemy import Integer, cast, func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.practitioner import Practitioner
from app.models.reservation import Reservation

# 鍵の種類（2つ組の1つ目）
PRACTITIONER_SLOTS = 7101
PATIENT_SLOTS = 7102
PATIENT_NUMBERS = 7103  # 患者番号の採番（id は使わないので 0）


class NoOpenPractitioner(Exception):
    """担当を自動で選ぶ道で、空いている担当がいなかった（囲みを抜けて鍵を放すための合図）。"""


def _has_slot_locks(db: AsyncSession) -> bool:
    """PostgreSQL のときだけ鍵を使う（patient_match と同じ逃げ道）。"""
    return getattr(getattr(db.get_bind(), "dialect", None), "name", "") == "postgresql"


async def lock_booking_slots(
    db: AsyncSession,
    *,
    practitioner_ids: Iterable[int | None] = (),
    patient_ids: Iterable[int | None] = (),
) -> None:
    """担当と患者さんの枠の鍵を、決まった順で取る。確定（commit）か取り消し（rollback）まで持つ。"""
    if not _has_slot_locks(db):
        return
    for kind, ids in ((PRACTITIONER_SLOTS, practitioner_ids), (PATIENT_SLOTS, patient_ids)):
        for one in sorted({i for i in ids if i is not None}):
            await db.execute(select(func.pg_advisory_xact_lock(cast(kind, Integer), cast(one, Integer))))


async def lock_patient_numbers(db: AsyncSession) -> None:
    """患者番号（最大＋1）を読んでから書き終わるまで、1つの処理だけに採番させる。確定か取り消しまで持つ。

    同じ取引の中で患者さんの行を書き換えるなら、その前に取る（書いたあとに取ると、鍵を持って同じ行を書く処理と待ち合う）。
    """
    if _has_slot_locks(db):
        await db.execute(select(func.pg_advisory_xact_lock(cast(PATIENT_NUMBERS, Integer), cast(0, Integer))))


@asynccontextmanager
async def booking_slots_held(
    db: AsyncSession,
    *,
    practitioner_ids: Iterable[int | None] = (),
    patient_ids: Iterable[int | None] = (),
    moving: Sequence[Reservation] = (),
) -> AsyncIterator[None]:
    """枠の鍵を取って、重なりを確かめる間を囲む。書くのは抜けたあと（鍵は外側の確定まで残る）。

    - 中で断った（例外を出した）ら、その場で鍵を放す。LINE はこのあと同じ接続のまま、近い候補の文を作って送る。
    - moving は、これから動かす予約。今の担当・患者さんの鍵も取り、鍵を取ったあとの行に読み直す
      （読んでから鍵を取るまでの間に、別の処理が動かした・終わらせたことがある）。
    - 中で確定（commit）しない。
    """
    if not _has_slot_locks(db):
        yield
        return
    practitioners, patients = set(practitioner_ids), set(patient_ids)
    columns = [column.key for column in inspect(Reservation).column_attrs]  # 読み込み済みの患者さん・担当は消さない
    while True:
        practitioners |= {r.practitioner_id for r in moving}
        patients |= {r.patient_id for r in moving}
        savepoint = await db.begin_nested()
        try:
            await lock_booking_slots(db, practitioner_ids=practitioners, patient_ids=patients)
            for reservation in sorted(moving, key=lambda r: r.id):
                # 予約に結びつく記録（通知・チャット）を書いている途中の処理は待たない。書き換える処理だけを待つ
                await db.refresh(reservation, attribute_names=columns, with_for_update={"key_share": True})
        except BaseException:
            await savepoint.rollback()
            raise
        if all(r.practitioner_id in practitioners and r.patient_id in patients for r in moving):
            break
        # 待つ間に別の担当（患者さん）へ動いていた。後から足すと取る順が崩れるので、放して取り直す
        await savepoint.rollback()
    try:
        yield
    except BaseException:
        await savepoint.rollback()
        raise
    await savepoint.commit()


async def bookable_practitioner_ids(db: AsyncSession) -> list[int]:
    """担当を自動で選ぶ道（ホットペッパー・ホームページ・チャット）が鍵を取る相手。選ばれうる担当の全員。"""
    if not _has_slot_locks(db):
        return []
    return list((await db.execute(select(Practitioner.id).where(Practitioner.bookable()))).scalars().all())
