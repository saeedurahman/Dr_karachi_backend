"""add whatsapp coexistence columns and status table

Revision ID: a1c7f9d2b6e4
Revises: 39d36332b63b
Create Date: 2026-12-07 10:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = 'a1c7f9d2b6e4'
down_revision: Union[str, None] = '39d36332b63b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE whatsapp_messages ADD COLUMN IF NOT EXISTS source VARCHAR(20);")
    op.execute("ALTER TABLE whatsapp_conversations ADD COLUMN IF NOT EXISTS contact_name VARCHAR(255);")
    op.execute(
        "ALTER TABLE whatsapp_conversations "
        "ADD COLUMN IF NOT EXISTS contact_synced_at TIMESTAMP WITH TIME ZONE;"
    )
    op.execute("""
    CREATE TABLE IF NOT EXISTS whatsapp_coexistence_status (
        waba_id VARCHAR(64) PRIMARY KEY,
        event VARCHAR(64) NOT NULL,
        reason VARCHAR(64),
        initiated_by VARCHAR(32),
        event_at TIMESTAMP WITH TIME ZONE NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
    );
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS whatsapp_coexistence_status;")
    op.execute("ALTER TABLE whatsapp_conversations DROP COLUMN IF EXISTS contact_synced_at;")
    op.execute("ALTER TABLE whatsapp_conversations DROP COLUMN IF EXISTS contact_name;")
    op.execute("ALTER TABLE whatsapp_messages DROP COLUMN IF EXISTS source;")
