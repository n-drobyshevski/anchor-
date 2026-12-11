"""study_job and study_card gain the kind 'web'

/web (docs/decisions.md S2): a question answered from the open web
rides the research pipeline as its own job kind, `study_job.kind =
'web'`, counted against its own daily quota (WEB_SEARCH_PER_DAY). Its
answer's sentences are kept as `study_card(kind='web')` rows, each with
the verbatim quote and the page it came from, so «Сохранить карточкой»
can adopt them through the ordinary adopt path; /notes does not list
them (the answer message is where they are shown).

Reversible. Downgrade deletes the web jobs (their clips and cards go
with them, ON DELETE CASCADE) and any stray web card, then narrows both
checks back.

Revision ID: b8e3d5a1c7f9
Revises: f2c6a8e1d4b7
Create Date: 2026-12-11 18:10:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b8e3d5a1c7f9'
down_revision: Union[str, Sequence[str], None] = 'f2c6a8e1d4b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JOB_KINDS_BEFORE = "'study', 'read'"
JOB_KINDS = "'study', 'read', 'web'"
CARD_KINDS_BEFORE = "'technique', 'routine', 'checkin_format', 'definition', 'lens'"
CARD_KINDS = "'technique', 'routine', 'checkin_format', 'definition', 'lens', 'web'"


def _replace(table: str, name: str, kinds: str) -> None:
    op.drop_constraint(name, table, type_='check')
    op.create_check_constraint(name, table, f'kind in ({kinds})')


def upgrade() -> None:
    """Upgrade schema."""
    _replace('study_job', 'ck_study_job_kind', JOB_KINDS)
    _replace('study_card', 'ck_study_card_kind', CARD_KINDS)


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DELETE FROM study_card WHERE kind = 'web'")
    op.execute("DELETE FROM study_job WHERE kind = 'web'")
    _replace('study_card', 'ck_study_card_kind', CARD_KINDS_BEFORE)
    _replace('study_job', 'ck_study_job_kind', JOB_KINDS_BEFORE)
