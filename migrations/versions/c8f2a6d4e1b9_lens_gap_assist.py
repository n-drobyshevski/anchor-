"""lens garden assist (L6a): `lens_gap_draft`, and what an Echo write was for

docs/decisions.md, "L6a -- the garden may check a gap, apply a link and
draft a note". A tap on «применить» under a garden `link` gap queues a
job that writes one line saying why the two lens notes connect; the
line waits in `lens_gap_draft` until «Да, записать» puts it into both
notes' «## Связи» footer through vaultd (`POST /v1/echo/links`), or
the user declines it, or it expires.

- `lens_gap_draft`: the gap (CASCADE), the kind (`link`, or `note` for a
  drafted missing note), the status, the text while it can still be
  written (a CHECK ties it to `ready`/`writing`), the lens notes read
  and the `vault_file.disk_sha256` of each when it was made, an error
  code, the Telegram card's id and its times. At most one live draft
  per gap. No debug view: it holds model text made from lens notes.
- `echo_changeset.purpose` (`research` for every existing row, `link`,
  `note`) and `echo_changeset.lens_gap_draft_id` (SET NULL).

Reversible. Downgrade deletes the link and note ledger rows (vaultd's
undo store still holds their changesets until its TTL) and the drafts.

Revision ID: c8f2a6d4e1b9
Revises: d6a1f4c8b2e7
Create Date: 2026-12-11 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'c8f2a6d4e1b9'
down_revision: Union[str, Sequence[str], None] = 'd6a1f4c8b2e7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'lens_gap_draft',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('gap_id', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(), nullable=False),
        sa.Column('status', sa.String(), server_default=sa.text("'queued'"), nullable=False),
        sa.Column('text', sa.String(), nullable=True),
        sa.Column(
            'note_ids', postgresql.ARRAY(sa.Integer()), server_default=sa.text("'{}'"), nullable=False
        ),
        sa.Column(
            'note_shas', postgresql.ARRAY(sa.String()), server_default=sa.text("'{}'"), nullable=False
        ),
        sa.Column('error_code', sa.String(), nullable=True),
        sa.Column('message_id', sa.BigInteger(), nullable=True),
        sa.Column('offered_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['gap_id'], ['lens_gap.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.CheckConstraint("kind in ('link', 'note')", name='ck_lens_gap_draft_kind'),
        sa.CheckConstraint(
            "status in ('queued', 'ready', 'writing', 'written', 'declined', 'failed', "
            "'expired', 'stale')",
            name='ck_lens_gap_draft_status',
        ),
        sa.CheckConstraint(
            "(status in ('ready', 'writing')) = (text is not null)", name='ck_lens_gap_draft_text'
        ),
        sa.CheckConstraint("char_length(text) <= 6000", name='ck_lens_gap_draft_text_len'),
        sa.CheckConstraint(
            "cardinality(note_ids) = cardinality(note_shas)", name='ck_lens_gap_draft_shas'
        ),
        sa.CheckConstraint(
            "error_code ~ '^[a-z][a-z_]{0,39}$'", name='ck_lens_gap_draft_error_code'
        ),
    )
    op.create_index('ix_lens_gap_draft_gap_id', 'lens_gap_draft', ['gap_id'])
    op.create_index(
        'ux_lens_gap_draft_live',
        'lens_gap_draft',
        ['gap_id'],
        unique=True,
        postgresql_where=sa.text("status in ('queued', 'ready', 'writing')"),
    )
    op.add_column(
        'echo_changeset',
        sa.Column('purpose', sa.String(), server_default=sa.text("'research'"), nullable=False),
    )
    op.add_column('echo_changeset', sa.Column('lens_gap_draft_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        'echo_changeset_lens_gap_draft_id_fkey',
        'echo_changeset',
        'lens_gap_draft',
        ['lens_gap_draft_id'],
        ['id'],
        ondelete='SET NULL',
    )
    op.create_check_constraint(
        'ck_echo_changeset_purpose', 'echo_changeset', "purpose in ('research', 'link', 'note')"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("delete from echo_changeset where purpose <> 'research'")
    op.drop_constraint('ck_echo_changeset_purpose', 'echo_changeset', type_='check')
    op.drop_constraint('echo_changeset_lens_gap_draft_id_fkey', 'echo_changeset', type_='foreignkey')
    op.drop_column('echo_changeset', 'lens_gap_draft_id')
    op.drop_column('echo_changeset', 'purpose')
    op.drop_index('ux_lens_gap_draft_live', table_name='lens_gap_draft')
    op.drop_index('ix_lens_gap_draft_gap_id', table_name='lens_gap_draft')
    op.drop_table('lens_gap_draft')
