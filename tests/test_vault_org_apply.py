"""V2 of anchor-vault-org-plan.md, the owner's decision on «Применить»:
the bot's side of the link sentence (docs/decisions.md, «Применить»
follows the link grammar).

- app/vault/client.py: vaultd's 409 `{"error": "bridges_full"}` on
  `POST /v1/echo/links` is the one rule refusal it reads, as
  `LensLinkPut.refused`; any other 409 stays CONFLICT, the bare 403
  REFUSED.
- app/core/lens_assist.py: the prompt for the line no longer names
  «Связи», says where the sentence goes, and keeps it readable from
  either note and grounded in the two notes only.

(echo_write, Telegram and the Mini App: tests/test_echo_write_links.py,
tests/test_lens_apply_tg.py and tests/test_miniapp_knowledge.py.)
"""

from __future__ import annotations

import pytest
from vault_stub import TOKEN, start_stub

from app.core import lens_assist
from app.vault import errors
from app.vault.client import LENS_LINK_RULE_REFUSALS, LensLinkPut, VaultClient
from app.vault.errors import VaultError

ROUTE = "/v1/echo/links"
NOTES = [("Lens/A.md", "a" * 64), ("Lens/B.md", "b" * 64)]


@pytest.fixture
async def stub():
    stub, server = await start_stub()
    yield stub
    await server.close()


async def _post(stub) -> LensLinkPut:
    return await VaultClient(stub.url, TOKEN).post_lens_link(NOTES, "обе о регуляции", "echo_x")


async def test_bridges_full_is_read_as_its_own_refusal(stub):
    stub.respond("POST", ROUTE, 409, {"error": "bridges_full"})
    put = await _post(stub)
    assert put == LensLinkPut(files=0, replayed=False, refused="bridges_full")
    assert LENS_LINK_RULE_REFUSALS == frozenset({"bridges_full"})


@pytest.mark.parametrize(
    "body",
    [
        {"error": "plan_changed"},
        {"error": "bridges_full", "path": "Lens/A.md"},
        {"refused": "bridges_full"},
        "bridges_full",
    ],
)
async def test_any_other_409_is_a_conflict(stub, body):
    stub.respond("POST", ROUTE, 409, body)
    with pytest.raises(VaultError) as exc:
        await _post(stub)
    assert exc.value.code == errors.CONFLICT


async def test_the_bare_403_is_still_refused(stub):
    stub.respond("POST", ROUTE, 403, "")
    with pytest.raises(VaultError) as exc:
        await _post(stub)
    assert exc.value.code == errors.REFUSED


async def test_a_written_answer_has_no_refusal(stub):
    stub.respond("POST", ROUTE, 200, {"files": 2, "written": [], "replayed": False})
    assert await _post(stub) == LensLinkPut(files=2, replayed=False, refused=None)


def test_the_line_prompt_follows_the_link_grammar():
    prompt = lens_assist.LINK_PROMPT
    assert "Связи" not in prompt
    assert "«Мостики»" in prompt and "в конец текста" in prompt
    assert "одно предложение со ссылкой" in prompt
    assert "читаться из обеих" in prompt
    assert "не начинай с названия заметки" in prompt and "«эта заметка»" in prompt
    assert "только на то, что написано в этих двух заметках" in prompt
