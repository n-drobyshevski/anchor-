"""packet_site, site_suggest, packet_candidate: packet sites the owner approves

/study's packets (PACKET_FORUMS / PACKET_GUIDES / PACKET_REF) were env
lists only. With RESEARCH_SOURCES_ENABLED they grow, and only by a tap
(app/core/packets.py; docs/decisions.md, "Packet sites the owner
approves"):

- `packet_site`: the owner's word on one domain of one packet, `add` or
  `remove`, one row per (packet, domain). Effective packet = env list
  minus removed plus added, env order first.
- `site_suggest`: one «Подобрать сайты» run (the research model with its
  web search, asked about the packet's kind and the saved topic names
  only). Counted by `local_date` for its daily quota; `queued` ->
  `done` | `failed`; `message_id` / `sent_at` are its one Telegram
  message, as on `interest_suggest_batch`.
- `packet_candidate`: a domain that might belong in a packet. `filtered`
  (a search for the packet returned a page there and the allowlist
  dropped it -- the host only) or `suggested` (from a `site_suggest`
  run, SET NULL, with its screened one-line `why`, at most 120).
  `open` -> `added` | `dismissed` on a tap; `epoch` rides every button,
  as on `interest_suggest_batch`.

**Debug views**, content-free: `debug.packet_site` has ids, the action
and the time; `debug.site_suggest` has ids, status, error code, local
date, cost and times; `debug.packet_candidate` has ids, origin, status,
the seen count and times. No packet, no domain, no why, no epoch, no
message id: which sites the owner reads says what they care about.

Reversible: the downgrade drops the views, then the tables (candidates
first, they point at `site_suggest`).

Revision ID: b7e3d9a2c5f1
Revises: f3a8c1d6b2e4
Create Date: 2026-12-11 23:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'b7e3d9a2c5f1'
down_revision: Union[str, Sequence[str], None] = 'f3a8c1d6b2e4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEBUG_ROLE = 'anchor_debug'

# Explicit column lists, never `*` (9e4b2c7a1f05's rule).
DEBUG_VIEWS: dict[str, str] = {
    'packet_site': 'id, action, created_at',
    'site_suggest': 'id, status, error_code, local_date, usd_cost, created_at, finished_at, sent_at',
    'packet_candidate': (
        'id, origin, status, seen_count, suggest_id, first_seen_at, last_seen_at, decided_at'
    ),
}


def _grant_debug(views: Sequence[str]) -> None:
    grants = '\n'.join(f'GRANT SELECT ON debug.{name} TO {DEBUG_ROLE};' for name in views)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{DEBUG_ROLE}') THEN
                {grants}
            END IF;
        END
        $$
    """)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'packet_site',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('packet', sa.String(), nullable=False),
        sa.Column('domain', sa.String(), nullable=False),
        sa.Column('action', sa.String(), nullable=False),
        sa.Column(
            'created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False
        ),
        sa.CheckConstraint("packet in ('forums', 'guides', 'ref')", name='ck_packet_site_packet'),
        sa.CheckConstraint("action in ('add', 'remove')", name='ck_packet_site_action'),
        sa.CheckConstraint(
            'char_length(domain) between 3 and 253', name='ck_packet_site_domain_length'
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('packet', 'domain', name='uq_packet_site_packet_domain'),
    )

    op.create_table(
        'site_suggest',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('packet', sa.String(), nullable=False),
        sa.Column('status', sa.String(), server_default=sa.text("'queued'"), nullable=False),
        sa.Column('error_code', sa.String(), nullable=True),
        sa.Column('local_date', sa.Date(), nullable=False),
        sa.Column(
            'usd_cost', sa.Numeric(precision=10, scale=6), server_default=sa.text('0'), nullable=False
        ),
        sa.Column('message_id', sa.BigInteger(), nullable=True),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            'created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False
        ),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("packet in ('forums', 'guides', 'ref')", name='ck_site_suggest_packet'),
        sa.CheckConstraint(
            "status in ('queued', 'done', 'failed')", name='ck_site_suggest_status'
        ),
        sa.CheckConstraint(
            'message_id is null or sent_at is not null', name='ck_site_suggest_sent'
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_site_suggest_local_date', 'site_suggest', ['local_date'])

    op.create_table(
        'packet_candidate',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('packet', sa.String(), nullable=False),
        sa.Column('domain', sa.String(), nullable=False),
        sa.Column('origin', sa.String(), nullable=False),
        sa.Column('why', sa.String(), nullable=True),
        sa.Column('seen_count', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('status', sa.String(), server_default=sa.text("'open'"), nullable=False),
        sa.Column('epoch', sa.String(), nullable=False),
        sa.Column('suggest_id', sa.Integer(), nullable=True),
        sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "packet in ('forums', 'guides', 'ref')", name='ck_packet_candidate_packet'
        ),
        sa.CheckConstraint(
            "origin in ('filtered', 'suggested')", name='ck_packet_candidate_origin'
        ),
        sa.CheckConstraint(
            "status in ('open', 'added', 'dismissed')", name='ck_packet_candidate_status'
        ),
        sa.CheckConstraint(
            'char_length(domain) between 3 and 253', name='ck_packet_candidate_domain_length'
        ),
        sa.CheckConstraint(
            'why is null or char_length(why) <= 120', name='ck_packet_candidate_why_length'
        ),
        sa.CheckConstraint('seen_count >= 1', name='ck_packet_candidate_seen_count'),
        sa.CheckConstraint("epoch ~ '^[a-z2-7]{6}$'", name='ck_packet_candidate_epoch'),
        sa.CheckConstraint(
            "(status = 'open') = (decided_at is null)", name='ck_packet_candidate_decided'
        ),
        sa.ForeignKeyConstraint(['suggest_id'], ['site_suggest.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('packet', 'domain', name='uq_packet_candidate_packet_domain'),
    )
    op.create_index(
        'ix_packet_candidate_packet_status', 'packet_candidate', ['packet', 'status']
    )

    for name, columns in DEBUG_VIEWS.items():
        op.execute(f'CREATE VIEW debug.{name} AS SELECT {columns} FROM public.{name}')
    _grant_debug(list(DEBUG_VIEWS))


def downgrade() -> None:
    """Downgrade schema."""
    for name in DEBUG_VIEWS:
        op.execute(f'DROP VIEW IF EXISTS debug.{name}')
    op.drop_index('ix_packet_candidate_packet_status', table_name='packet_candidate')
    op.drop_table('packet_candidate')
    op.drop_index('ix_site_suggest_local_date', table_name='site_suggest')
    op.drop_table('site_suggest')
    op.drop_table('packet_site')
