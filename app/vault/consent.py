"""`/vault notes on|off`: the user's consent to notes being read (8e plan sections 5-6).

While `user_state.notes_consent` is false, nothing of either class is
indexed or retrieved. Turning it off deletes everything derived from
notes: every `role='note'` file row, which cascades to both chunk
tables through their composite keys, and to the lens notes and links.
L3: the garden's runs and gaps hold lens titles but no key to a file,
so the cascade never reaches them; `lens.delete_garden` removes them
in the same transaction. It is one transaction, so there is never a
moment with consent off and chunks, lens notes or gaps still present. /delete
resets the flag too (purge.reset_values), so a wipe cannot be undone by
the next pass re-reading the same classified notes.

Neither direction needs a two-step confirm: `off` deletes only a
derived index, rebuildable from the vault, and `on` reads nothing the
user has not already classified.

**The one user_state field app/vault/ writes**, with its window's two
timestamps (`notes_consent_until`, `notes_warned_until`). The package
otherwise changes no user_state field (tests/test_vault_isolation.py
pins that only this module writes UserState, and only these columns). It uses a
targeted UPDATE, never update_state: consent is not a live control of
the persona, and it has exactly one writer.
"""

from __future__ import annotations

import datetime

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import UserState, VaultFile
from app.vault import lens


async def set_notes_consent(
    session: AsyncSession, on: bool, *, until: datetime.datetime | None = None
) -> int:
    """Set consent and commit. Returns how many note file rows `off` deleted.

    Access windows: `on` takes the moment the window lapses (`until`,
    computed by app/core/access_windows.py from NOTES_WINDOW_DAYS), and
    turning on again while on is how a window is extended. The reminder
    mark is cleared either way, so a new window gets its own reminder.
    Lapsing calls this with `on=False`: it is `/vault notes off`, with
    the same deletion.
    """
    if on and until is None:
        raise ValueError("notes consent is a window: `on` needs an `until`")
    await session.execute(
        update(UserState)
        .where(UserState.id == 1)
        .values(
            notes_consent=on,
            notes_consent_until=until if on else None,
            notes_warned_until=None,
        )
    )
    deleted = 0
    if not on:
        result = await session.execute(delete(VaultFile).where(VaultFile.role == "note"))
        deleted = result.rowcount or 0
        await lens.delete_garden(session)
    await session.commit()
    return deleted


async def mark_notes_warned(session: AsyncSession, until: datetime.datetime) -> None:
    """Record that the "closes tomorrow" reminder went out for the window
    ending at `until` (app/core/access_windows.py), and commit."""
    await session.execute(
        update(UserState).where(UserState.id == 1).values(notes_warned_until=until)
    )
    await session.commit()
