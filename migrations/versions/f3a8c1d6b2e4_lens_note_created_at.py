"""lens_note.created_at: when a lens note's row (and its id) was made

A `lens_note` row is keyed by its `vault_file`, so the row -- and its
id -- is made anew whenever the note's file is (moved or renamed, out
of the lens and back, missing from one vault pass). A garden gap
stores the ids its notes had when it was raised, and finds a note that
is no longer there by its stored title (app/core/lens_graph.py's
`match_gap_notes`). A row made at or before the gap was raised cannot
be the gap's note under a new id -- the gap would have stored its id --
so only a row made after the gap is a candidate. That needs the row's
own birth time, which `updated_at` (moved by every edit) is not.

- `lens_note.created_at`: set by app/vault/lens.py's `store` on insert.
  Existing rows take their `updated_at`, the latest they can have been
  made: a row re-keyed after a gap still counts as made after it.
- `debug.lens_note` gains `created_at` (a time, no content).

Reversible: the downgrade drops the column and the view's column.

Revision ID: f3a8c1d6b2e4
Revises: e1a7c3f9b2d4
Create Date: 2026-12-11 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'f3a8c1d6b2e4'
down_revision: Union[str, Sequence[str], None] = 'e1a7c3f9b2d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEBUG_ROLE = 'anchor_debug'
VIEW_BEFORE = 'id, vault_file_id, kind, body_hash, chars, updated_at, cardinality(aliases) as alias_count'
VIEW_AFTER = VIEW_BEFORE + ', created_at'


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'lens_note',
        sa.Column(
            'created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False
        ),
    )
    op.execute('UPDATE lens_note SET created_at = updated_at')
    # A new column at the end: CREATE OR REPLACE keeps the grant.
    op.execute(f'CREATE OR REPLACE VIEW debug.lens_note AS SELECT {VIEW_AFTER} FROM public.lens_note')


def downgrade() -> None:
    """Downgrade schema."""
    # A column cannot leave a view through CREATE OR REPLACE.
    op.execute('DROP VIEW IF EXISTS debug.lens_note')
    op.execute(f'CREATE VIEW debug.lens_note AS SELECT {VIEW_BEFORE} FROM public.lens_note')
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{DEBUG_ROLE}') THEN
                GRANT SELECT ON debug.lens_note TO {DEBUG_ROLE};
            END IF;
        END
        $$
    """)
    op.drop_column('lens_note', 'created_at')
