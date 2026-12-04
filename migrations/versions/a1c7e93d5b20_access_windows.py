"""access windows: 14 days for /vault notes and /claude library

Two standing switches become windows (docs/decisions.md, "Access windows
for notes and the library"):

- `user_state.notes_consent_until`: when `/vault notes on` lapses. Lapsing
  is `/vault notes off` (app/vault/consent.py): everything derived from
  notes is deleted.
- `oauth_connection.library_until`: when `/claude library on` lapses
  (read and write both).
- `*_warned_until`: the `until` a "closes tomorrow" reminder was sent
  for, so one window gets one reminder and an extension gets its own.

Switches that are on when this migration runs get a window from now, so
nothing closes on deploy and nothing stays open forever. Timestamps
only, no text.

Reversible. Downgrade drops the four columns; the switches stay as they
are.

Revision ID: a1c7e93d5b20
Revises: f3b8d1c6a2e9
Create Date: 2026-12-04 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'a1c7e93d5b20'
down_revision: Union[str, Sequence[str], None] = 'f3b8d1c6a2e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column('user_state', sa.Column('notes_consent_until', TS, nullable=True))
    op.add_column('user_state', sa.Column('notes_warned_until', TS, nullable=True))
    op.add_column('oauth_connection', sa.Column('library_until', TS, nullable=True))
    op.add_column('oauth_connection', sa.Column('library_warned_until', TS, nullable=True))
    op.execute(
        "UPDATE user_state SET notes_consent_until = now() + interval '14 days' "
        "WHERE notes_consent"
    )
    op.execute(
        "UPDATE oauth_connection SET library_until = now() + interval '14 days' "
        "WHERE library_read AND revoked_at IS NULL"
    )


def downgrade() -> None:
    op.drop_column('oauth_connection', 'library_warned_until')
    op.drop_column('oauth_connection', 'library_until')
    op.drop_column('user_state', 'notes_warned_until')
    op.drop_column('user_state', 'notes_consent_until')
