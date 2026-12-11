"""Claude's write caps may be lifted for a while: `vault_status.claude_unlimited_until`

`/claude limits off [часы]` (app/core/claude_write_limits.py's
`lift`): until this moment every cap is at its spec's maximum, for the
bot and, through the usual push/reconcile, for vaultd. NULL, or a moment
already past, means the caps in force are the user's own settings again.
The vault sync pass's reconcile pushes them back to vaultd once it has
passed, so nothing needs to run at the end.

Reversible: the downgrade drops the column.

Revision ID: e1a7c3f9b2d4
Revises: c8f2a6d4e1b9
Create Date: 2026-12-11 21:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e1a7c3f9b2d4"
down_revision: Union[str, None] = "c8f2a6d4e1b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "vault_status",
        sa.Column("claude_unlimited_until", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("vault_status", "claude_unlimited_until")
