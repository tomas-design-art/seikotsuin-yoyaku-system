"""LINE自動予約の会話の記録（line_autopilot_logs）を、90日で消す（Claude Code の案。オーナーの確認を PR でもらう）。

記録には患者さんの文がそのまま入る。患者さん全員に公開すると量も増えるので、調べ物に要る期間だけ残す。
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest

from app.config import Settings, settings
from app.models.line_autopilot_log import LineAutopilotLog
from app.services import hold_expiration
from app.utils.datetime_jst import now_jst
from tests.test_line_change_cancel_real_db import clinic
from tests.test_line_staff_stop_real_db import _rows


async def _clean_up(sessions, ages: list[int], days: int = 90) -> list[str]:
    async with sessions() as db:
        for age in ages:
            db.add(LineAutopilotLog(
                line_user_id="U-sample", event_type="text", received_text=f"{age}日前", steps=[],
                created_at=now_jst() - timedelta(days=age, minutes=1),
            ))
        await db.commit()
    with (
        patch.object(hold_expiration, "async_session", sessions),
        patch.object(settings, "line_autopilot_log_retention_days", days),
    ):
        await hold_expiration.cleanup_line_autopilot_logs()
    return [row.received_text for row in await _rows(sessions, LineAutopilotLog)]


@pytest.mark.asyncio
async def test_records_older_than_ninety_days_are_deleted():
    async with clinic() as (sessions, _ids):
        assert await _clean_up(sessions, [0, 30, 89, 90, 200]) == ["0日前", "30日前", "89日前"]


@pytest.mark.parametrize("days", [0, -1])
@pytest.mark.asyncio
async def test_zero_keeps_everything(days):
    """0 は「消さない」。書きまちがいで全部消えないようにする。"""
    async with clinic() as (sessions, _ids):
        assert await _clean_up(sessions, [0, 200], days) == ["0日前", "200日前"]


def test_the_default_is_ninety_days():
    assert Settings.model_fields["line_autopilot_log_retention_days"].default == 90
