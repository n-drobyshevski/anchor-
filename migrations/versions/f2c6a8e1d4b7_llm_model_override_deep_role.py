"""llm_model_override.role gains 'deep'

The heavy work that reads a week at a time (the idle reflect and its
lens round, the weekly review and its lens round, skill drafting) gets
its own model role, DEEP_MODEL, apart from the safety model it used to
borrow: it may move (to the Claude subscription, say) while the welfare
classifier, which must answer in seconds, stays where it is. A pick for
it is a row like any other role's.

`ROLES` below is the full list after this revision; app/llm/models.py's
`ROLES` must equal it (tests/test_llm_model_override_migration.py).

Reversible. Downgrade deletes the deep row, if any (the deep work goes
back to following the safety model), then narrows the check.

Revision ID: f2c6a8e1d4b7
Revises: a9d3f7c2e5b1
Create Date: 2026-12-11 16:20:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f2c6a8e1d4b7'
down_revision: Union[str, Sequence[str], None] = 'a9d3f7c2e5b1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROLES_BEFORE = (
    "'persona', 'cheap', 'safety', 'judge', 'garden', 'suggest', 'research', 'welfare_shadow'"
)
ROLES = (
    "'persona', 'cheap', 'safety', 'judge', 'garden', 'suggest', 'research', 'deep', "
    "'welfare_shadow'"
)


def _replace(roles: str) -> None:
    op.drop_constraint('ck_llm_model_override_role', 'llm_model_override', type_='check')
    op.create_check_constraint(
        'ck_llm_model_override_role', 'llm_model_override', f'role in ({roles})'
    )


def upgrade() -> None:
    """Upgrade schema."""
    _replace(ROLES)


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DELETE FROM llm_model_override WHERE role = 'deep'")
    _replace(ROLES_BEFORE)
