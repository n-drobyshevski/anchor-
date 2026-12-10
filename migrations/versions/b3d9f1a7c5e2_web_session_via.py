"""Mini App: web_session.via, how a session was signed in

docs/miniapp/README.md. A web session is now either `browser`
(passphrase + Telegram code, as before) or `miniapp` (Telegram's
initData, exchanged at POST /api/miniapp/session). The Mini App's own
endpoints (`/api/miniapp/*`) answer only a `miniapp` session; every row
that exists today was signed in the browser way, hence the default.

Reversible: downgrade drops the column.

Revision ID: b3d9f1a7c5e2
Revises: e5a9c3d7f1b4
Create Date: 2026-12-10 00:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'b3d9f1a7c5e2'
down_revision: Union[str, Sequence[str], None] = 'e5a9c3d7f1b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'web_session',
        sa.Column('via', sa.Text(), nullable=False, server_default='browser'),
    )
    op.create_check_constraint(
        'ck_web_session_via', 'web_session', "via IN ('browser', 'miniapp')"
    )


def downgrade() -> None:
    op.drop_constraint('ck_web_session_via', 'web_session', type_='check')
    op.drop_column('web_session', 'via')
