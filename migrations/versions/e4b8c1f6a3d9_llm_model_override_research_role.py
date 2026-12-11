"""llm_model_override.role gains 'research'

Research (/study, /read, /interests run, idle research, lens research
and its query) gets its own model role, RESEARCH_MODEL, apart from the
safety model it used to borrow: research may move (to the Claude
subscription, say) while the welfare classifier, which must answer in
seconds, stays where it is. A pick for it is a row like any other role's.

`ROLES` below is the full list after this revision; app/llm/models.py's
`ROLES` must equal it (tests/test_llm_model_override_migration.py).

Reversible. Downgrade deletes the research row, if any (research goes
back to following the safety model), then narrows the check.

Revision ID: e4b8c1f6a3d9
Revises: c7e2a9d4f1b6
Create Date: 2026-12-11 10:05:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e4b8c1f6a3d9'
down_revision: Union[str, Sequence[str], None] = 'c7e2a9d4f1b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROLES_BEFORE = "'persona', 'cheap', 'safety', 'judge', 'garden', 'suggest', 'welfare_shadow'"
ROLES = (
    "'persona', 'cheap', 'safety', 'judge', 'garden', 'suggest', 'research', 'welfare_shadow'"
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
    op.execute("DELETE FROM llm_model_override WHERE role = 'research'")
    _replace(ROLES_BEFORE)
