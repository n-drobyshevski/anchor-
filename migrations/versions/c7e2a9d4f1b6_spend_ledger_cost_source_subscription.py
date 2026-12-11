"""spend_ledger.cost_source gains 'subscription'

The Claude subscription route (app/llm/claude_sub.py) charges nothing
per call, so its ledger rows carry usd_cost 0 and say so with a third
kind of number: 'subscription'. Without it a $0 row would read as a
vendor figure or as our arithmetic, and neither is true. The route's
daily call cap counts these rows.

Reversible. Downgrade sets the subscription rows' cost_source to NULL
(the "does not know" value b2d5f8a13c47 kept for exactly this kind of
row) before narrowing the check back; usd_cost, tokens and the rows
themselves stay.

Revision ID: c7e2a9d4f1b6
Revises: b3d9f1a7c5e2
Create Date: 2026-12-11 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c7e2a9d4f1b6'
down_revision: Union[str, Sequence[str], None] = 'b3d9f1a7c5e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

BEFORE = "cost_source is null or cost_source in ('vendor', 'computed')"
AFTER = "cost_source is null or cost_source in ('vendor', 'computed', 'subscription')"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_spend_ledger_cost_source', 'spend_ledger', type_='check')
    op.create_check_constraint('ck_spend_ledger_cost_source', 'spend_ledger', AFTER)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('ck_spend_ledger_cost_source', 'spend_ledger', type_='check')
    op.execute(
        "UPDATE spend_ledger SET cost_source = NULL WHERE cost_source = 'subscription'"
    )
    op.create_check_constraint('ck_spend_ledger_cost_source', 'spend_ledger', BEFORE)
