"""add patients.line_reminder_enabled (前の日のリマインドを送るか)

予約の前の日の17時ごろに LINE で自動のリマインドを送る。要らないと言われた患者さんの分は、スタッフが
患者さんの画面のチェックで外す（正解の一覧 N3・N4・オーナーの判断 2026-12-31）。

初めは全員が「送る」。既定値つきの列を足すだけなので、今ある行は書き換えない（表を長く止めない）。
同じ名前の列がすでにあれば足さない。

Revision ID: 034_patient_line_reminder
Revises: 033_patient_line_autopilot_stop
Create Date: 2026-12-31
"""
from alembic import op


revision = "034_patient_line_reminder"
down_revision = "033_patient_line_autopilot_stop"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE patients ADD COLUMN IF NOT EXISTS line_reminder_enabled BOOLEAN NOT NULL DEFAULT true")


def downgrade() -> None:
    op.execute("ALTER TABLE patients DROP COLUMN IF EXISTS line_reminder_enabled")
