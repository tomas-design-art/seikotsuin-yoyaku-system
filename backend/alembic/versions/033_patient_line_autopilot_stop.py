"""add patients.line_autopilot_stopped_at (スタッフが自動の返事を止めた日時)

LINE自動予約を、スタッフが患者さんごとに止められるようにする（正解の一覧 A12・オーナーの判断 2026-12-23）。
line_autopilot_enabled は「登録が済んで有効」の意味で、まだ登録していない人と止めた人を分けられないため、別の列にする。

空＝止めていない。既定値の無い、空にできる列を足すだけなので、今ある行は書き換えない（表を長く止めない）。
同じ名前の列がすでにあれば足さない。

Revision ID: 033_patient_line_autopilot_stop
Revises: 032_line_consult_color
Create Date: 2026-12-23
"""
from alembic import op


revision = "033_patient_line_autopilot_stop"
down_revision = "032_line_consult_color"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE patients ADD COLUMN IF NOT EXISTS line_autopilot_stopped_at TIMESTAMP WITH TIME ZONE")


def downgrade() -> None:
    op.execute("ALTER TABLE patients DROP COLUMN IF EXISTS line_autopilot_stopped_at")
