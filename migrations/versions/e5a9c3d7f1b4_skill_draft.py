"""skills: skill_draft, and the `skill_draft` idle kind

R3 of anchor-recall-skills-plan.md (section 5). Once a week the
`skill_draft` idle kind (app/core/idle/skill_draft.py) may draft up to two
methods that seem to help the user; each becomes a card the user adopts,
edits or declines (app/tg/skills.py). An adopted draft is written as a
`technique` memory with source 'skill' (app/core/skills.py).

- `skill_draft`: the drafted line (`text` <= 300), the scenes it rests
  on (`evidence_scene_ids`), the skill it would refine
  (`supersedes_memory_id`), its `state` (proposed, adopted, declined,
  expired, or retired: a skill the cap moved aside, kept so it can come
  back), the card it was shown on, the memory it became, and times.
  `/delete` empties it, `/export` carries it.
- `ck_idle_run_kind` gains `skill_draft`; it still equals
  app/core/idle's KINDS.
- `debug.skill_draft`: ids, states, counts and times, never the text.

Reversible: downgrade deletes the kind's runs, restores the constraint,
and drops the view and the table.

Revision ID: e5a9c3d7f1b4
Revises: d7b3f9e2a6c1
Create Date: 2026-12-04 23:50:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'e5a9c3d7f1b4'
down_revision: Union[str, Sequence[str], None] = 'd7b3f9e2a6c1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEBUG_ROLE = 'anchor_debug'
TS = sa.DateTime(timezone=True)

IDLE_KINDS_BEFORE = (
    "'backfill', 'consolidate', 'reflect', 'prebrief', 'critique', 'lens_garden', "
    "'lens_research', 'interest_suggest', 'research', 'canary'"
)
IDLE_KINDS_AFTER = (
    "'backfill', 'consolidate', 'reflect', 'prebrief', 'critique', 'lens_garden', "
    "'lens_research', 'interest_suggest', 'skill_draft', 'research', 'canary'"
)


def _replace_check(table: str, name: str, condition: str) -> None:
    op.drop_constraint(name, table, type_='check')
    op.create_check_constraint(name, table, condition)


def upgrade() -> None:
    op.create_table(
        'skill_draft',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('text', sa.String(), nullable=False),
        sa.Column(
            'evidence_scene_ids', postgresql.ARRAY(sa.BigInteger()),
            server_default=sa.text("'{}'"), nullable=False,
        ),
        sa.Column('supersedes_memory_id', sa.BigInteger(), nullable=True),
        sa.Column('state', sa.String(), server_default=sa.text("'proposed'"), nullable=False),
        sa.Column('card_message_id', sa.BigInteger(), nullable=True),
        sa.Column('memory_id', sa.BigInteger(), nullable=True),
        sa.Column('created_at', TS, server_default=sa.text('now()'), nullable=False),
        sa.Column('decided_at', TS, nullable=True),
        sa.CheckConstraint(
            "state in ('proposed', 'adopted', 'declined', 'expired', 'retired')",
            name='ck_skill_draft_state',
        ),
        sa.CheckConstraint('char_length(text) <= 300', name='ck_skill_draft_text'),
        sa.CheckConstraint(
            "(state = 'proposed') = (decided_at IS NULL)", name='ck_skill_draft_decided'
        ),
        sa.ForeignKeyConstraint(['supersedes_memory_id'], ['memory.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['memory_id'], ['memory.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_skill_draft_state_created', 'skill_draft', ['state', 'created_at'])
    op.execute(
        'CREATE VIEW debug.skill_draft AS SELECT id, state, '
        'cardinality(evidence_scene_ids) AS evidence, supersedes_memory_id, memory_id, '
        'created_at, decided_at FROM public.skill_draft'
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{DEBUG_ROLE}') THEN
                GRANT SELECT ON debug.skill_draft TO {DEBUG_ROLE};
            END IF;
        END
        $$
    """)
    _replace_check('idle_run', 'ck_idle_run_kind', f'kind in ({IDLE_KINDS_AFTER})')


def downgrade() -> None:
    op.execute("DELETE FROM idle_run WHERE kind = 'skill_draft'")
    _replace_check('idle_run', 'ck_idle_run_kind', f'kind in ({IDLE_KINDS_BEFORE})')
    op.execute('DROP VIEW IF EXISTS debug.skill_draft')
    op.drop_index('ix_skill_draft_state_created', table_name='skill_draft')
    op.drop_table('skill_draft')
