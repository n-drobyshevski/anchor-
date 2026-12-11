"""subscription_rate_limit: the Claude subscription's limits, as last seen

The Claude subscription route (app/llm/claude_sub.py) records every
`rate_limit_event` the CLI reports here, one row per window type
(`five_hour`, `seven_day`, `seven_day_opus`, `seven_day_sonnet`,
`overage`, plus our own `cooldown` after a bare 429), and reads it
before each call: a window past CLAUDE_SUB_SKIP_PERCENT, a live
rejection or overage in use, and the call waits.

Numbers and times only. **Debug view** `debug.subscription_rate_limit`
shows every column (granted to `anchor_debug` when the role exists, as
b8d24f6e0a17 explains).

Reversible. Downgrade drops the view, then the table; the route then
starts from no knowledge, which only means one call may run into a
limit it would otherwise have seen coming.

Revision ID: a9d3f7c2e5b1
Revises: e4b8c1f6a3d9
Create Date: 2026-12-11 10:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'a9d3f7c2e5b1'
down_revision: Union[str, Sequence[str], None] = 'e4b8c1f6a3d9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEBUG_ROLE = 'anchor_debug'

# Explicit column list, never `*` (9e4b2c7a1f05's rule).
VIEW_COLUMNS = 'rate_limit_type, status, utilization, resets_at, overage_status, observed_at'


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'subscription_rate_limit',
        sa.Column('rate_limit_type', sa.String(), nullable=False),
        sa.Column('status', sa.String(), nullable=False),
        sa.Column('utilization', sa.Numeric(5, 1), nullable=True),
        sa.Column('resets_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('overage_status', sa.String(), nullable=True),
        sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status in ('allowed', 'allowed_warning', 'rejected')",
            name='ck_subscription_rate_limit_status',
        ),
        sa.CheckConstraint(
            'utilization is null or (utilization >= 0 and utilization <= 100)',
            name='ck_subscription_rate_limit_utilization',
        ),
        sa.PrimaryKeyConstraint('rate_limit_type'),
    )
    op.execute(
        f'CREATE VIEW debug.subscription_rate_limit AS SELECT {VIEW_COLUMNS} '
        'FROM public.subscription_rate_limit'
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{DEBUG_ROLE}') THEN
                GRANT SELECT ON debug.subscription_rate_limit TO {DEBUG_ROLE};
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    """Downgrade schema."""
    op.execute('DROP VIEW IF EXISTS debug.subscription_rate_limit')
    op.drop_table('subscription_rate_limit')
