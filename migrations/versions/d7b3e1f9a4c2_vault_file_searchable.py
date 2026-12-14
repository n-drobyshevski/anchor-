"""vault_file.searchable: raw transcripts leave search_library

anchor-vault-org-plan.md section 8, milestone V4. `Anchor/settings.md`
may name `search_exclude` folders (inside `knowledge_folders`); vaultd's
manifest marks each note under one `searchable: false`
(vaultd/vaultd/classes.py, manifest.py), and the sync pass stores the
flag here. Such a note is still chunked and indexed -- consent, /export
and /delete treat it exactly as before -- but `search_library` and
`search_library_rows` skip its chunks in their own SQL statement, before
LIMIT (app/vault/_chunks.py).

- `vault_file.searchable`: boolean, not null, default true, so every
  existing row (and every row an old vaultd's manifest describes, which
  never carries the flag) stays searchable.
- Debug view: `debug.vault_file` gains `searchable`, appended with
  CREATE OR REPLACE (which keeps the grant). A boolean is not content:
  it says a note sits in an excluded folder, never which folder or
  note, and lets production check the flag arrives
  (`select searchable, count(*) from debug.vault_file group by 1`). The
  domains stay out of the view, as a6c1e9d4b7f2 decided.

Reversible: the downgrade restores the view's old columns and its grant,
then drops the column.

Revision ID: d7b3e1f9a4c2
Revises: a6c1e9d4b7f2
Create Date: 2026-12-14 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'd7b3e1f9a4c2'
down_revision: Union[str, Sequence[str], None] = 'a6c1e9d4b7f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEBUG_ROLE = 'anchor_debug'

# debug.vault_file as c3e8f5a1d2b6 left it (a6c1e9d4b7f2 did not touch it).
VAULT_FILE_VIEW_BEFORE = (
    'id, role, state, reason, memory_id, local_date, hold_id, '
    'disk_sha256 is not null as seen, render_digest is not null as rendered, '
    'missing_since, created_at, updated_at, note_class'
)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'vault_file',
        sa.Column('searchable', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    )
    op.execute(
        f'CREATE OR REPLACE VIEW debug.vault_file AS SELECT {VAULT_FILE_VIEW_BEFORE}, searchable '
        'FROM public.vault_file'
    )


def downgrade() -> None:
    """Downgrade schema."""
    # A column cannot leave a view through CREATE OR REPLACE.
    op.execute('DROP VIEW IF EXISTS debug.vault_file')
    op.execute(f'CREATE VIEW debug.vault_file AS SELECT {VAULT_FILE_VIEW_BEFORE} FROM public.vault_file')
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{DEBUG_ROLE}') THEN
                GRANT SELECT ON debug.vault_file TO {DEBUG_ROLE};
            END IF;
        END
        $$
    """)
    op.drop_column('vault_file', 'searchable')
