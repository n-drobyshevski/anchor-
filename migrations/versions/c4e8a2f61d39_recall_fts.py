"""recall: full-text indexes over messages and scene summaries

R1 of anchor-recall-skills-plan.md: `/find` searches the user's own past
dialogs. Two GIN expression indexes, nothing else:

- `ix_message_content_fts` on `to_tsvector('russian', content)`;
- `ix_scene_summary_fts` on `to_tsvector('russian', coalesce(summary, ''))`.

Expression indexes rather than the stored generated `tsv` columns the
plan first named (the `_NoteChunk.tsv` pattern): a stored column would
rewrite `message` under an ACCESS EXCLUSIVE lock and keep a second copy
of every message's words in the table, while an index needs only a
SHARE lock for the build (writes wait, reads do not; seconds at one
user's volume, and env.py's 30 s lock_timeout bounds the wait) and goes
away with its rows. app/core/recall.py's queries repeat these exact
expressions, which is what lets the planner use them.

No new data: the index is built from text the database already holds,
and `/delete` and the message retention sweep remove its entries with
their rows.

Reversible: downgrade drops both indexes.

Revision ID: c4e8a2f61d39
Revises: a1c7e93d5b20
Create Date: 2026-12-04 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c4e8a2f61d39'
down_revision: Union[str, Sequence[str], None] = 'a1c7e93d5b20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX ix_message_content_fts ON message "
        "USING gin (to_tsvector('russian', content))"
    )
    op.execute(
        "CREATE INDEX ix_scene_summary_fts ON scene "
        "USING gin (to_tsvector('russian', coalesce(summary, '')))"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_scene_summary_fts")
    op.execute("DROP INDEX IF EXISTS ix_message_content_fts")
