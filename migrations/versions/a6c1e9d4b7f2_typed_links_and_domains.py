"""typed links and domains: note_link.type, vault_file.domain/domain2,
and lens.notes() / lens.graph() that return them

anchor-vault-org-plan.md section 3, milestone V1. The vault now writes
typed relations as properties (`author`, `extends`, `opposes`,
`answers`) and a `domain` (plus an optional `domain2`) on every library
note; vaultd's graph reports both (vaultd/vaultd/graph.py,
frontmatter.py).

- `note_link.type`: `link` for a body link, else the property key, with
  a CHECK on the five words. Existing rows are body links, so the
  default fills them. There is no unique key to widen: the sync pass
  rewrites the whole table as a multiset keyed on (src, target, type)
  (app/vault/lens.py's `replace_links`).
- `vault_file.domain` and `vault_file.domain2`: nullable, each one of
  the six domains (a CHECK). Every knowledge and lens note has a
  `vault_file` row; nothing else gets a value.
- `lens.notes()` appends `domain, domain2` and `lens.graph()` appends
  `type`; every existing column stays, in the same order. A function's
  RETURNS TABLE cannot change in place, so each is dropped and created
  again, with the same SECURITY DEFINER, pinned search_path, `lens_read`
  id taken from the sequence before the query and row inserted after
  (e4c7a2d9b1f3's docstring), then REVOKE from PUBLIC and GRANT EXECUTE
  to `anchor_lens` again when the role exists.
- Debug view: `debug.note_link` gains `type` -- a link's kind, like
  the `outside` and `unresolved` flags beside it, so production can
  check that typed edges arrive (`select type, count(*) ...`). Appended
  with CREATE OR REPLACE, which keeps the grant. `debug.vault_file`
  does not gain `domain`/`domain2`: a domain is the user's own label
  for what a note is about, and plan section 3.3 does not ask for it
  there (tests/test_debug_views.py lists both as content). The sync
  pass logs how many notes' domains changed, as a count.

Reversible: the downgrade restores e4c7a2d9b1f3's exact functions and
grants, the view's old columns and its grant, and drops the columns.

Revision ID: a6c1e9d4b7f2
Revises: f3a8c1d6b2e4
Create Date: 2026-12-14 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'a6c1e9d4b7f2'
down_revision: Union[str, Sequence[str], None] = 'f3a8c1d6b2e4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEBUG_ROLE = 'anchor_debug'
LENS_ROLE = 'anchor_lens'

DOMAINS = "('philosophy', 'mind', 'technics', 'politics', 'art', 'religion')"
EDGE_TYPES = "('link', 'author', 'extends', 'opposes', 'answers')"

# The view as e4c7a2d9b1f3 left it.
NOTE_LINK_VIEW_BEFORE = (
    'id, src_file_id, dst_file_id, outside, unresolved_text is not null as unresolved'
)
VIEWS = {
    'note_link': (NOTE_LINK_VIEW_BEFORE, NOTE_LINK_VIEW_BEFORE + ', type'),
}

FUNCTIONS = ('lens.notes()', 'lens.graph()')

# e4c7a2d9b1f3's definitions, verbatim: the downgrade puts them back.
NOTES_FN_BEFORE = """
CREATE FUNCTION lens.notes()
RETURNS TABLE (
    id integer, kind text, title text, summary text, body text, chars integer,
    updated_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $fn$
#variable_conflict use_column
DECLARE
    n integer;
    call_id bigint;
BEGIN
    -- First, and outside the transaction's reach: a rollback that
    -- undoes the row below still leaves this id used (module docstring).
    call_id := nextval(pg_get_serial_sequence('public.lens_read', 'id'));
    RETURN QUERY
        SELECT ln.id, ln.kind::text, ln.title::text, ln.summary::text, ln.body::text,
               ln.chars, ln.updated_at
        FROM public.lens_note AS ln
        ORDER BY ln.title, ln.id;
    GET DIAGNOSTICS n = ROW_COUNT;
    INSERT INTO public.lens_read (id, fn, rows) VALUES (call_id, 'notes', n);
    RETURN;
END
$fn$
"""

GRAPH_FN_BEFORE = """
CREATE FUNCTION lens.graph()
RETURNS TABLE (src_title text, dst_title text, unresolved text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $fn$
#variable_conflict use_column
DECLARE
    n integer;
    call_id bigint;
BEGIN
    -- First, and outside the transaction's reach: a rollback that
    -- undoes the row below still leaves this id used (module docstring).
    call_id := nextval(pg_get_serial_sequence('public.lens_read', 'id'));
    RETURN QUERY
        SELECT e.src_title, e.dst_title, e.unresolved
        FROM (
            SELECT s.title::text AS src_title, d.title::text AS dst_title,
                   NULL::text AS unresolved
            FROM public.note_link AS l
            JOIN public.lens_note AS s ON s.vault_file_id = l.src_file_id
            JOIN public.lens_note AS d ON d.vault_file_id = l.dst_file_id
            UNION ALL
            SELECT s.title::text, NULL::text, l.unresolved_text::text
            FROM public.note_link AS l
            JOIN public.lens_note AS s ON s.vault_file_id = l.src_file_id
            WHERE l.unresolved_text IS NOT NULL
        ) AS e
        ORDER BY e.src_title, e.dst_title NULLS LAST, e.unresolved NULLS LAST;
    GET DIAGNOSTICS n = ROW_COUNT;
    INSERT INTO public.lens_read (id, fn, rows) VALUES (call_id, 'graph', n);
    RETURN;
END
$fn$
"""

NOTES_FN_AFTER = """
CREATE FUNCTION lens.notes()
RETURNS TABLE (
    id integer, kind text, title text, summary text, body text, chars integer,
    updated_at timestamptz, domain text, domain2 text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $fn$
#variable_conflict use_column
DECLARE
    n integer;
    call_id bigint;
BEGIN
    -- First, and outside the transaction's reach: a rollback that
    -- undoes the row below still leaves this id used (e4c7a2d9b1f3).
    call_id := nextval(pg_get_serial_sequence('public.lens_read', 'id'));
    RETURN QUERY
        SELECT ln.id, ln.kind::text, ln.title::text, ln.summary::text, ln.body::text,
               ln.chars, ln.updated_at, vf.domain::text, vf.domain2::text
        FROM public.lens_note AS ln
        JOIN public.vault_file AS vf ON vf.id = ln.vault_file_id
        ORDER BY ln.title, ln.id;
    GET DIAGNOSTICS n = ROW_COUNT;
    INSERT INTO public.lens_read (id, fn, rows) VALUES (call_id, 'notes', n);
    RETURN;
END
$fn$
"""

GRAPH_FN_AFTER = """
CREATE FUNCTION lens.graph()
RETURNS TABLE (src_title text, dst_title text, unresolved text, type text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $fn$
#variable_conflict use_column
DECLARE
    n integer;
    call_id bigint;
BEGIN
    -- First, and outside the transaction's reach: a rollback that
    -- undoes the row below still leaves this id used (e4c7a2d9b1f3).
    call_id := nextval(pg_get_serial_sequence('public.lens_read', 'id'));
    RETURN QUERY
        SELECT e.src_title, e.dst_title, e.unresolved, e.type
        FROM (
            SELECT s.title::text AS src_title, d.title::text AS dst_title,
                   NULL::text AS unresolved, l.type::text AS type
            FROM public.note_link AS l
            JOIN public.lens_note AS s ON s.vault_file_id = l.src_file_id
            JOIN public.lens_note AS d ON d.vault_file_id = l.dst_file_id
            UNION ALL
            SELECT s.title::text, NULL::text, l.unresolved_text::text, l.type::text
            FROM public.note_link AS l
            JOIN public.lens_note AS s ON s.vault_file_id = l.src_file_id
            WHERE l.unresolved_text IS NOT NULL
        ) AS e
        ORDER BY e.src_title, e.dst_title NULLS LAST, e.unresolved NULLS LAST, e.type;
    GET DIAGNOSTICS n = ROW_COUNT;
    INSERT INTO public.lens_read (id, fn, rows) VALUES (call_id, 'graph', n);
    RETURN;
END
$fn$
"""


def _replace_functions(notes_fn: str, graph_fn: str) -> None:
    """Drop and create both functions, then their grants, as e4c7a2d9b1f3 does."""
    for fn in FUNCTIONS:
        op.execute(f'DROP FUNCTION {fn}')
    op.execute(notes_fn)
    op.execute(graph_fn)
    for fn in FUNCTIONS:
        op.execute(f'REVOKE ALL ON FUNCTION {fn} FROM PUBLIC')
    grants = '\n'.join(f'GRANT EXECUTE ON FUNCTION {fn} TO {LENS_ROLE};' for fn in FUNCTIONS)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{LENS_ROLE}') THEN
                {grants}
            END IF;
        END
        $$
    """)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'note_link',
        sa.Column('type', sa.String(), server_default=sa.text("'link'"), nullable=False),
    )
    op.create_check_constraint('ck_note_link_type', 'note_link', f'type in {EDGE_TYPES}')
    op.add_column('vault_file', sa.Column('domain', sa.String(), nullable=True))
    op.add_column('vault_file', sa.Column('domain2', sa.String(), nullable=True))
    op.create_check_constraint('ck_vault_file_domain', 'vault_file', f'domain in {DOMAINS}')
    op.create_check_constraint('ck_vault_file_domain2', 'vault_file', f'domain2 in {DOMAINS}')

    # New columns at the end: CREATE OR REPLACE keeps the grants.
    for name, (_before, after) in VIEWS.items():
        op.execute(f'CREATE OR REPLACE VIEW debug.{name} AS SELECT {after} FROM public.{name}')

    _replace_functions(NOTES_FN_AFTER, GRAPH_FN_AFTER)


def downgrade() -> None:
    """Downgrade schema."""
    _replace_functions(NOTES_FN_BEFORE, GRAPH_FN_BEFORE)

    # A column cannot leave a view through CREATE OR REPLACE.
    for name, (before, _after) in VIEWS.items():
        op.execute(f'DROP VIEW IF EXISTS debug.{name}')
        op.execute(f'CREATE VIEW debug.{name} AS SELECT {before} FROM public.{name}')
    grants = '\n'.join(f'GRANT SELECT ON debug.{name} TO {DEBUG_ROLE};' for name in VIEWS)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{DEBUG_ROLE}') THEN
                {grants}
            END IF;
        END
        $$
    """)

    op.drop_constraint('ck_vault_file_domain2', 'vault_file', type_='check')
    op.drop_constraint('ck_vault_file_domain', 'vault_file', type_='check')
    op.drop_column('vault_file', 'domain2')
    op.drop_column('vault_file', 'domain')
    op.drop_constraint('ck_note_link_type', 'note_link', type_='check')
    op.drop_column('note_link', 'type')
