"""移行 033（患者の表に、自動の返事を止めた日時の列を足す）を、本物の PostgreSQL で流して確かめる。

患者さんの表は毎日使っているので、今ある行を書き換えないこと・やり直せること（列があれば足さない）・戻せることを固定する。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from tests.test_line_change_cancel_real_db import _patient, clinic

VERSION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "033_patient_line_autopilot_stop.py"


def _load():
    spec = importlib.util.spec_from_file_location("migration_033", VERSION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _run(sessions, direction: str) -> None:
    def on(connection) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            getattr(_load(), direction)()

    async with sessions() as db:
        await (await db.connection()).run_sync(on)
        await db.commit()


async def _column(sessions) -> tuple | None:
    async with sessions() as db:
        row = (
            await db.execute(
                text(
                    "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = 'patients' "
                    "AND column_name = 'line_autopilot_stopped_at'"
                )
            )
        ).first()
        return tuple(row) if row else None


async def _row_versions(sessions) -> list[tuple]:
    """行の置き場所と版（書き換えると変わる）。"""
    async with sessions() as db:
        return [tuple(row) for row in (await db.execute(text("SELECT id, ctid::text, xmin::text FROM patients"))).all()]


@pytest.mark.asyncio
async def test_the_column_is_added_without_rewriting_the_rows_and_can_be_taken_back():
    async with clinic() as (sessions, _ids):
        await _patient(sessions)
        await _run(sessions, "downgrade")  # 033 の前の形に戻す（表は models から作られている）
        before = (await _column(sessions), await _row_versions(sessions))
        await _run(sessions, "upgrade")
        await _run(sessions, "upgrade")  # 列がすでにあれば足さない
        after = (await _column(sessions), await _row_versions(sessions))
        async with sessions() as db:
            stopped = await db.scalar(text("SELECT count(*) FROM patients WHERE line_autopilot_stopped_at IS NOT NULL"))
        await _run(sessions, "downgrade")
        await _run(sessions, "downgrade")
        taken_back = await _column(sessions)

    assert before[0] is None and len(before[1]) == 1
    assert after[0] == ("timestamp with time zone", "YES", None), "models の列と同じ形"
    assert after[1] == before[1], "今ある行を書き換えている"
    assert stopped == 0
    assert taken_back is None
