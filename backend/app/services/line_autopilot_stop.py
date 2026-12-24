"""LINE自動予約：スタッフが患者さんごとに自動の返事を止める・動かす・LINE の連携を外す
（正解の一覧 A12・A13、場面と言い方の正誤表 CD65・CD67）。

- 止めた人の LINE には、A8（自動予約の人ではない人）と同じく何もしない。それを決めるのは stopped_line_ids。
  処理の途中で止められた1通は、予約を書く直前の ensure_not_stopped で止まる。
- どの操作も、途中の会話（下書き・確認）を捨てる。あとで動かしたとき・別の人が使ったときに、古い［はい］が生き返らない。
"""
from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.line_user_state import LineUserState
from app.models.patient import Patient
from app.services.line_debounce import clear_debounce
from app.services.line_state import reset_user_conversation
from app.utils.datetime_jst import now_jst


class StoppedWhileAnswering(Exception):
    """1通を処理している最中に、スタッフが自動の返事を止めた。"""


async def stopped_line_ids(db: AsyncSession, line_user_ids: Collection[str]) -> set[str]:
    """渡した LINE のうち、スタッフが自動の返事を止めた患者さんのもの。

    同じ LINE が2人以上の患者に付いていたら、1人でも止めていれば止める（止めたのに返事が出る方を避ける。
    Claude Code が決めたこと）。
    """
    rows = await db.execute(
        select(Patient.line_id).where(
            Patient.line_id.in_(line_user_ids), Patient.line_autopilot_stopped_at.is_not(None)
        )
    )
    return set(rows.scalars().all())


async def is_stopped_line(db: AsyncSession, line_user_id: str | None) -> bool:
    return bool(line_user_id) and line_user_id in await stopped_line_ids(db, {line_user_id})


async def ensure_not_stopped(db: AsyncSession, line_user_id: str) -> None:
    """予約を入れる・動かす・取り消す直前の確かめ。処理の始めのあとで止められていたら StoppedWhileAnswering。

    患者さんの行を commit まで押さえるので、「確かめたあと、書き終わる前に止まった」は起きない（止める方が、書き終わるのを待つ）。
    """
    rows = await db.execute(
        select(Patient.line_autopilot_stopped_at).where(Patient.line_id == line_user_id).with_for_update(read=True)
    )
    if any(rows.scalars().all()):
        raise StoppedWhileAnswering


async def stop_auto_reply(db: AsyncSession, patient: Patient) -> None:
    """自動の返事を止める。呼んだ側で commit する。

    ちょうど1通を処理している最中なら、その会話の行は待たずに飛ばす（止めをすぐ効かせるため）。
    その1通が残した確認は、止めている間は使われず、動かすとき・外すときに捨てる。
    """
    patient.line_autopilot_stopped_at = now_jst()
    await _drop_conversation(db, patient.line_id, wait=False)


async def resume_auto_reply(db: AsyncSession, patient: Patient) -> None:
    """もう一度動かす（スタッフだけができる）。呼んだ側で commit する。"""
    await _drop_conversation(db, patient.line_id, wait=True)
    patient.line_autopilot_stopped_at = None


async def unlink_line(db: AsyncSession, patient: Patient) -> None:
    """患者さんから LINE を外す。止めの印は患者さんに付くものなので残す。呼んだ側で commit する。

    会話の行には、確定した予約の控えなど前の患者さんの話も入っているので、下書きだけでなく行ごと消す。
    処理中の1通があれば、終わるのを待ってから消す（受信の処理と同じ、会話 → 患者 の順に触る）。
    """
    await db.execute(delete(LineUserState).where(LineUserState.line_user_id == patient.line_id))
    clear_debounce(patient.line_id)
    patient.line_id = None
    patient.line_autopilot_enabled = False


async def _drop_conversation(db: AsyncSession, line_user_id: str | None, *, wait: bool) -> None:
    """途中の下書き・確認・モードと、まとめ待ちの文を捨てる。会話の行が無ければ作らない。"""
    if not line_user_id:
        return
    free = await db.execute(
        select(LineUserState.id).where(LineUserState.line_user_id == line_user_id).with_for_update(skip_locked=not wait)
    )
    if free.scalar_one_or_none() is not None:
        await reset_user_conversation(db, line_user_id, reason="staff_stop")
    clear_debounce(line_user_id)
