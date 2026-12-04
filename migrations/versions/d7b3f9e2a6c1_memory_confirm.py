"""memory confirmation: memory_candidate, and the switch in user_state

R2 of anchor-recall-skills-plan.md. With «Спрашивать перед записью» on,
a fact the extractor would have written to memory is held here instead,
and a daily card asks the user about it (app/core/memory_confirm.py).

- `memory_candidate`: the held fact (`kind`, `text` <= 300, `confidence`,
  the memory it would supersede), its `state` (pending, accepted,
  rejected, expired), the card it was shown on, and when it was decided.
  `/delete` empties it, `/export` carries it; a decided row is deleted
  30 days after its decision.
- `user_state.memory_confirm`: the switch, off (today's behaviour).
- `user_state.memory_card_on`: the local date of the last card, so
  there is at most one a day.
- `debug.memory_candidate`: ids, kinds, states and times, never the text.

Reversible: downgrade drops the view, the table and both columns.

Revision ID: d7b3f9e2a6c1
Revises: c4e8a2f61d39
Create Date: 2026-12-04 23:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'd7b3f9e2a6c1'
down_revision: Union[str, Sequence[str], None] = 'c4e8a2f61d39'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEBUG_ROLE = 'anchor_debug'
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column(
        'user_state',
        sa.Column('memory_confirm', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    )
    op.add_column('user_state', sa.Column('memory_card_on', sa.Date(), nullable=True))
    op.create_table(
        'memory_candidate',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('kind', sa.String(), nullable=False),
        sa.Column('text', sa.String(), nullable=False),
        sa.Column('confidence', sa.Float(), nullable=False),
        sa.Column('supersedes_id', sa.BigInteger(), nullable=True),
        sa.Column('state', sa.String(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column('card_message_id', sa.BigInteger(), nullable=True),
        sa.Column('memory_id', sa.BigInteger(), nullable=True),
        sa.Column('created_at', TS, server_default=sa.text('now()'), nullable=False),
        sa.Column('decided_at', TS, nullable=True),
        sa.CheckConstraint(
            "kind in ('identity', 'preference', 'event')", name='ck_memory_candidate_kind'
        ),
        sa.CheckConstraint(
            "state in ('pending', 'accepted', 'rejected', 'expired')",
            name='ck_memory_candidate_state',
        ),
        sa.CheckConstraint('char_length(text) <= 300', name='ck_memory_candidate_text'),
        sa.CheckConstraint(
            "(state = 'pending') = (decided_at IS NULL)", name='ck_memory_candidate_decided'
        ),
        sa.ForeignKeyConstraint(['supersedes_id'], ['memory.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['memory_id'], ['memory.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'ix_memory_candidate_state_created', 'memory_candidate', ['state', 'created_at']
    )
    op.execute(
        'CREATE VIEW debug.memory_candidate AS SELECT id, kind, confidence, state, '
        'created_at, decided_at FROM public.memory_candidate'
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{DEBUG_ROLE}') THEN
                GRANT SELECT ON debug.memory_candidate TO {DEBUG_ROLE};
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    op.execute('DROP VIEW IF EXISTS debug.memory_candidate')
    op.drop_index('ix_memory_candidate_state_created', table_name='memory_candidate')
    op.drop_table('memory_candidate')
    op.drop_column('user_state', 'memory_card_on')
    op.drop_column('user_state', 'memory_confirm')
