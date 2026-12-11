"""study_job.auto: web searches chat starts on its own have their own quota

With WEB_AUTO_ENABLED, a chat turn may start a web search by itself
(app/core/web_auto.py, docs/decisions.md S2): a detector reads the
user's latest message alone and, when it calls for a search, queues the
same `kind='web'` job /web queues. Those jobs count against their own
daily quota (`WEB_AUTO_PER_DAY`), never /web's, so they are marked:

- `study_job.auto`: true for a web job chat started, false for every
  other (default false, so existing /web jobs stay in /web's quota).
- `ck_study_job_auto`: `not auto or kind = 'web'`. Only a web job can
  be auto.

`debug.study_job` gains `auto`: how many searches chat started a day is
a count over a flag, nothing the user wrote.

Reversible. Downgrade puts the view back and drops the constraint and
the column; an auto job becomes an ordinary /web job.

Revision ID: d6a1f4c8b2e7
Revises: b8e3d5a1c7f9
Create Date: 2026-12-11 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'd6a1f4c8b2e7'
down_revision: Union[str, Sequence[str], None] = 'b8e3d5a1c7f9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEBUG_ROLE = 'anchor_debug'
# Migration c2e7a9f4b1d6's columns, then the new one at the end
# (CREATE OR REPLACE VIEW may only add columns after the existing ones).
VIEW_BEFORE = (
    'id, kind, status, searches_used, pins_used, usd_cost, error_code, local_date, '
    'created_at, finished_at, manual'
)
VIEW_AFTER = VIEW_BEFORE + ', auto'


def _grant() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{DEBUG_ROLE}') THEN
                GRANT SELECT ON debug.study_job TO {DEBUG_ROLE};
            END IF;
        END
        $$
    """)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'study_job',
        sa.Column('auto', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    )
    op.create_check_constraint('ck_study_job_auto', 'study_job', "not auto or kind = 'web'")
    op.execute(f'CREATE OR REPLACE VIEW debug.study_job AS SELECT {VIEW_AFTER} FROM public.study_job')
    _grant()


def downgrade() -> None:
    """Downgrade schema."""
    op.execute('DROP VIEW IF EXISTS debug.study_job')
    op.execute(f'CREATE VIEW debug.study_job AS SELECT {VIEW_BEFORE} FROM public.study_job')
    _grant()
    op.drop_constraint('ck_study_job_auto', 'study_job', type_='check')
    op.drop_column('study_job', 'auto')
