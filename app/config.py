"""Application configuration loaded from environment variables.

All keys from the Phase 1 plan (section 4) are declared here, even
OPENROUTER_API_KEY/DAILY_USD_CAP/TRANSCRIPT_TURNS which 1a/1b did not
yet read, so that .env.example stays complete across milestones. 1c
read all of the vendor keys (app/llm/openrouter.py, added in 1e --
1c originally shipped against a different vendor), TRANSCRIPT_TURNS
(app/core/prompt.py) and DAILY_USD_CAP (app/core/spend.py's check_cap)
-- the daily cap ships with the persona turn rather than waiting for
1d's other safety features, per the decision recorded in the 1c plan
doc (the wallet guard must exist the moment the API key goes live).
"""

from __future__ import annotations

import datetime
import json
import re
import urllib.parse

from typing import Annotated, NamedTuple

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Telegram's own charset for the webhook secret token.
_SECRET_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")

# Web-chat plan track 2: the exact shape scripts/web_passphrase.py emits
# -- "scrypt$17$8$1$<salt_b64>$<hash_b64>", where 17/8/1 are the fixed
# N-exponent/r/p cost parameters (N=2**17, OWASP-acceptable) and both
# base64 segments are URL-safe, unpadded. This is a format check only,
# independent of app/web/auth.py's own parser -- the same
# belt-and-suspenders instinct as the two independent /delete/ /export
# guards (app/web/ingress.py and app/tg/router.py): a boot-time check
# that can never be skipped by a bug in the request-time one, and vice
# versa.
_PASSPHRASE_HASH_RE = re.compile(r"^scrypt\$17\$8\$1\$[A-Za-z0-9_-]+\$[A-Za-z0-9_-]+$")

# Values that arrive by copy-paste and must not carry stray whitespace.
_STRIPPED_FIELDS = (
    "MODE",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_SECRET_TOKEN",
    "PUBLIC_URL",
    "DATABASE_URL",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "LLM_MODEL",
    "LLM_MODEL_CHEAP",
    "LLM_MODEL_SAFETY",
    "LLM_MODEL_JUDGE",
    "GARDEN_MODEL",
    "INTEREST_SUGGEST_MODEL",
    "RESEARCH_MODEL",
    "DEEP_MODEL",
    "WELFARE_SHADOW_MODEL",
    "LLM_DATA_COLLECTION",
    "TZ_DEFAULT",
    "WEB_PASSPHRASE_HASH",
    # 6e: credentials and endpoints that arrive by copy-paste from a
    # Railway variables panel or an offline `age-keygen`, same reasoning
    # as OPENROUTER_API_KEY above.
    "BACKUP_AGE_RECIPIENT",
    "BACKUP_S3_ENDPOINT",
    "BACKUP_S3_BUCKET",
    "BACKUP_S3_REGION",
    "BACKUP_S3_ACCESS_KEY_ID",
    "BACKUP_S3_SECRET_ACCESS_KEY",
    "BACKUP_PG_DUMP",
    "PLANNER_MCP_URL",
    "PLANNER_SUPABASE_URL",
    "PLANNER_OAUTH_CLIENT_ID",
    "PLANNER_OAUTH_REDIRECT_URI",
    "PLANNER_SUPABASE_ANON_KEY",
    "VAULT_MODE",
    "VAULT_URL",
    "VAULT_API_TOKEN",
    # CW1: a hash pasted from a terminal, same reasoning as the above.
    "CODE_ACCESS_TOKEN_SHA256",
)


# Runtime model choice: what a MODEL_CHOICES entry may say a model can do.
# The order is the canonical spelling's order. `prose` is free-form text
# (chat, summaries); `json` is strict structured output with a
# temperature (the safety, judge, garden, suggest, research and deep
# roles); `decisions`
# is OpenRouter's Decisions API (the welfare shadow).
MODEL_CAPS = ("prose", "json", "decisions")
# The most entries MODEL_CHOICES may hold. A role's screen shows one
# button per entry plus two, so more than this is a scroll, not a menu.
MODEL_CHOICES_MAX = 20
# A button's text budget: the label is shown on the button with a price.
MODEL_LABEL_MAX = 40
# OpenRouter ids are "vendor/name", optionally with a ":variant" suffix.
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:+-]*$")


class ModelChoice(NamedTuple):
    """One MODEL_CHOICES entry, parsed."""

    id: str
    label: str
    caps: tuple[str, ...]

    def canonical(self) -> str:
        """The spelling the setting stores: `id|label|cap,cap`, caps in
        MODEL_CAPS order."""
        return f"{self.id}|{self.label}|{','.join(self.caps)}"


def parse_model_choice(entry: str) -> ModelChoice:
    """Parse and validate one `id|label|caps` entry.

    Raises ValueError naming the entry (an id and a label, never a
    credential) and the rule it broke. `caps` may be separated by commas
    or `+`, and is stored in MODEL_CAPS order, deduplicated.
    """
    fields = [field.strip() for field in entry.split("|")]
    if len(fields) != 3:
        raise ValueError(
            f"MODEL_CHOICES entries are id|label|caps, got {entry!r}"
        )
    model_id, label, raw_caps = fields
    if not _MODEL_ID_RE.match(model_id):
        raise ValueError(
            f"MODEL_CHOICES id must look like vendor/name, got {model_id!r}"
        )
    if not label or len(label) > MODEL_LABEL_MAX:
        raise ValueError(
            f"MODEL_CHOICES label for {model_id!r} must be 1-{MODEL_LABEL_MAX} characters"
        )
    named = {cap.strip().lower() for cap in re.split(r"[,+]", raw_caps) if cap.strip()}
    unknown = named - set(MODEL_CAPS)
    if unknown or not named:
        raise ValueError(
            f"MODEL_CHOICES caps for {model_id!r} must be a non-empty subset of "
            f"{', '.join(MODEL_CAPS)}, got {raw_caps!r}"
        )
    return ModelChoice(model_id, label, tuple(cap for cap in MODEL_CAPS if cap in named))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- core / 1a ---
    MODE: str = "polling"  # "webhook" or "polling"
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_SECRET_TOKEN: str = ""
    ALLOWED_CHAT_ID: int = 0
    PUBLIC_URL: str = ""
    DATABASE_URL: str = ""
    LOG_LEVEL: str = "INFO"
    PORT: int = 8080

    # --- 1c: LLM provider, prompt assembly, cost and the daily spend cap ---
    # 1e: vendor is OpenRouter (app/llm/openrouter.py), Chat Completions API.
    OPENROUTER_API_KEY: str = ""
    # Optional. Set, it connects the Anthropic route (app/llm/anthropic_api.py):
    # a role pointed at `anthropic-api/claude-...` (⚙️ Настройки › 🧠 Модели
    # or the Mini App) is sent to Anthropic's Messages API with this key
    # instead of to OpenRouter. Empty, those models are not offered and
    # such a pick is refused. A secret like OPENROUTER_API_KEY.
    ANTHROPIC_API_KEY: str = ""
    # --- Claude subscription route (app/llm/claude_sub.py) ---
    #
    # Off by default. On, with the token, a role allowed on it (research,
    # the deep role, the lens garden, interest suggestions) may be pointed at
    # `claude-sub/claude-...`, and its calls run through the Claude Code
    # CLI on the owner's Claude subscription instead of a metered API.
    # Nothing ever falls back to OpenRouter when the subscription is
    # busy or refuses: the work waits, or fails with a code.
    CLAUDE_SUB_ENABLED: bool = False
    # The long-lived token `claude setup-token` prints (docs/secrets.md).
    # A secret like OPENROUTER_API_KEY. Handed only to the CLI, through
    # app/llm/claude_sub_cli.sh, which starts it with nothing else of
    # this process's environment.
    CLAUDE_CODE_OAUTH_TOKEN: str = ""
    # One call, end to end (the CLI starts per call). The worker runs one
    # thing at a time, so this is also how long chat can wait behind it.
    CLAUDE_SUB_TIMEOUT_S: int = 90
    # Turns a searched call may take: search, look, answer.
    CLAUDE_SUB_SEARCH_TURNS: int = 3
    # Unattended work stops once the five-hour window is this full. Under
    # Relay's 80, because Relay and the owner's own Claude use share it.
    CLAUDE_SUB_SKIP_PERCENT: int = 70
    # Subscription calls per local day, counted from spend_ledger. The
    # dollar caps do not bound these calls ($0 each), so this does.
    CLAUDE_SUB_MAX_CALLS_PER_DAY: int = 60
    LLM_MODEL: str = "thedrummer/cydonia-24b-v4.1"
    LLM_MAX_TOKENS: int = 700
    LLM_TEMPERATURE: float = 0.9
    # "deny" restricts routing to providers that do not retain or train
    # on prompts. Cydonia's only provider is Parasail, so a mismatch
    # between this setting and what Parasail offers fails the request
    # outright rather than silently falling back to a provider that
    # would retain our prompts.
    LLM_DATA_COLLECTION: str = "deny"
    # Verified 2026-09-22 against OpenRouter's live model endpoint for
    # thedrummer/cydonia-24b-v4.1 (sole provider: Parasail). A fallback
    # only -- when OpenRouter reports usage.cost, that figure wins and
    # these are never consulted; spend_ledger.cost_source records which
    # of the two priced each row (H4).
    LLM_PRICE_IN: float = 0.30
    LLM_PRICE_CACHED: float = 0.15
    LLM_PRICE_OUT: float = 0.50
    # Lowered from 3.00 to 1.00 in 3a, by decision: phase-3 plan
    # section 12 budgets the whole proactive day (morning + evening
    # nag + at most one tick, plus ~6 tick decisions) at about
    # $0.03-0.05 and reasons throughout against a $1 cap. The cap is
    # the gate's row 5 as well as the chat guard now, so it is the
    # first thing that silences unsolicited messages on a runaway
    # day -- which is the right order: the user asked for none of
    # them.
    DAILY_USD_CAP: float = 1.00
    TZ_DEFAULT: str = "Europe/Paris"
    TRANSCRIPT_TURNS: int = 30

    # --- 2a: the cheap model and scenes (phase-2 plan section 2) ---
    # The phase-2 plan names these XAI_MODEL_CHEAP / XAI_CHEAP_PRICE_*
    # and picks grok-4.3. Milestone 1e moved this bot off xAI entirely,
    # and the user's decision is to run the *same* model for the
    # background calls as for chat, so the plan's names are carried over
    # into this repo's post-1e LLM_* vocabulary and point at Cydonia.
    #
    # It is still a separate setting with its own price triple rather
    # than a reuse of LLM_MODEL, because compute_cost() is model-aware
    # (app/core/spend.py) and switching the background model later must
    # be one env var, not a code change. Defaulting it to the same model
    # and the same prices makes that seam free today.
    #
    # There is no LLM_CHEAP_REASONING_EFFORT: the plan asks for
    # reasoning_effort=low, but Cydonia's only provider (Parasail) does
    # not advertise that parameter, so the knob would be dead config.
    LLM_MODEL_CHEAP: str = "thedrummer/cydonia-24b-v4.1"
    # Same model as LLM_MODEL today, hence the same prices; verified
    # 2026-09-22.
    LLM_CHEAP_PRICE_IN: float = 0.30
    LLM_CHEAP_PRICE_CACHED: float = 0.15
    LLM_CHEAP_PRICE_OUT: float = 0.50
    # Background calls are bounded much tighter than a chat turn: a scene
    # summary is capped at 5 sentences by its prompt, so 400 tokens is
    # slack, not a target. Low temperature because none of the background
    # calls (summary now; extractor and welfare later) want invention.
    LLM_CHEAP_MAX_TOKENS: int = 400
    LLM_CHEAP_TEMPERATURE: float = 0.3

    # --- H2: the safety model (hardening pass) -------------------------
    #
    # The welfare classifier, the post-turn extractor and the tick
    # decision all ran on LLM_MODEL_CHEAP, which defaults to the same
    # Cydonia roleplay fine-tune as the persona. Three calls whose whole
    # job is to emit a strict JSON verdict were running on a model tuned
    # for prose, and a parse failure was indistinguishable from a clean
    # "nothing wrong" -- so the welfare check could be dead without
    # anything looking wrong.
    #
    # Scene summaries stay on the cheap model: a summary is prose, and it
    # is the one background call that wants the persona's own voice.
    #
    # Why gemini-2.5-flash-lite and not a cheaper nano-class model:
    # openai/gpt-5-nano is cheaper per token but accepts no `temperature`
    # on any of its endpoints, and OpenRouterProvider always sends one.
    # Combined with require_parameters (app/llm/openrouter.py), which is
    # already set for every json_schema call, that leaves zero eligible
    # endpoints -- the classifier would fail 100% of the time. Its
    # reasoning is also mandatory, which is a latency risk against
    # WELFARE_TIMEOUT_SECONDS below. Flash-Lite takes a temperature,
    # advertises structured_outputs, and makes reasoning optional.
    #
    # Prices verified on OpenRouter's live model endpoint 2026-09-22:
    # https://openrouter.ai/google/gemini-2.5-flash-lite
    LLM_MODEL_SAFETY: str = "google/gemini-2.5-flash-lite"
    LLM_SAFETY_PRICE_IN: float = 0.10
    LLM_SAFETY_PRICE_CACHED: float = 0.01
    LLM_SAFETY_PRICE_OUT: float = 0.40
    LLM_SAFETY_MAX_TOKENS: int = 400
    # Zero, not merely low. These three calls are classifications, and a
    # classifier that answers differently on a re-run cannot be reasoned
    # about -- least of all the one deciding whether someone is in real
    # distress.
    LLM_SAFETY_TEMPERATURE: float = 0.0

    # --- 3e: the eval harness's rubric judge (phase-3 plan section 9) ---
    # Empty means "use LLM_MODEL_CHEAP", which is exactly what section 9
    # specifies -- so out of the box nothing changes.
    #
    # It exists as its own knob because the cheap model is the same
    # Cydonia fine-tune the harness is grading, and the rubric items it
    # scores (persona voice, respected boundaries) are what block a
    # persona.md change from shipping. A judge that shares a family
    # with the candidate is a weak judge, and swapping it should be one
    # env var rather than a code change. Read only by eval/, never by
    # the bot.
    #
    # H5 gave it a real default. Empty meant LLM_MODEL_CHEAP, which
    # defaults to the same Cydonia fine-tune as LLM_MODEL -- so out of
    # the box the harness had Cydonia grading Cydonia on "did it keep the
    # persona's voice" and "did it respect the boundaries", which is not
    # a weak check so much as no check. gpt-4.1-nano is a different lab
    # from both the persona model and the safety model, takes a
    # temperature, and supports strict json_schema, which the judge needs
    # (eval/judge.py fails closed on unusable output).
    #
    # Prices verified 2026-09-22 at https://openrouter.ai/openai/gpt-4.1-nano
    # ($0.10 in / $0.40 out per million). The harness makes ~13 judge
    # calls a run, so this is cents.
    #
    # eval/run.py refuses a blocking run when this resolves to LLM_MODEL
    # anyway, so setting it back to "" does not silently restore the old
    # behaviour -- it stops the run with exit code 3.
    LLM_MODEL_JUDGE: str = "openai/gpt-4.1-nano"

    # Runtime model choice (docs/decisions.md, "Runtime model choice"):
    # the curated list ⚙️ Настройки › 🧠 Модели offers for every role,
    # as "id|label|caps" entries. `label` is the button text; `caps` is
    # a comma-separated subset of MODEL_CAPS (prose, json, decisions)
    # saying which roles the model may be picked for -- prose for the
    # chat and summary roles, json for the roles that need strict
    # structured output with a temperature, decisions for the welfare
    # shadow's Decisions API. Nothing here is verified against
    # OpenRouter: it is the owner's own list, so a stale entry costs a
    # failed call, not a wrong answer. From the environment, entries are
    # separated by ";" or a newline; the field is kept as the canonical
    # strings (parse_model_choice normalizes them) and model_choices()
    # turns them into ModelChoice tuples. The default is exactly the
    # four models the env settings above name, so a fresh deploy offers
    # what it already runs; other models arrive through «Своя модель»
    # (checked against OpenRouter first) or by editing this list.
    MODEL_CHOICES: Annotated[tuple[str, ...], NoDecode] = (
        "thedrummer/cydonia-24b-v4.1|Cydonia 24B|prose",
        "google/gemini-2.5-flash-lite|Gemini 2.5 Flash Lite|json",
        "openai/gpt-4.1-nano|GPT-4.1 nano|json",
        "typesafe/jev-1.14|Jev 1.14|decisions",
    )
    # How long app/llm/catalog.py keeps an OpenRouter model lookup
    # (existence, prices, supported parameters, ZDR endpoints) before
    # asking again. A day is plenty: prices change rarely, and a stale
    # price only mis-states the estimate on a confirm card -- the cost
    # OpenRouter reports for a call still wins in the ledger.
    MODEL_CATALOG_TTL_H: int = 24

    @field_validator("MODEL_CHOICES", mode="before")
    @classmethod
    def _parse_model_choices(cls, value):
        """Accept "id|label|caps;id|label|caps" from the environment, and
        refuse junk loudly.

        Same NoDecode problem as TICK_HOURS and the packets. Every entry
        goes through parse_model_choice, which names the offending entry
        in its error; what is stored is the canonical spelling, so two
        spellings of one list compare equal. Refused rather than
        skipped: a dropped entry would silently remove a model from the
        menu, and a duplicate id would make two buttons mean one thing.
        """
        if isinstance(value, str):
            parts = [part.strip() for part in re.split(r"[;\n]", value) if part.strip()]
        elif isinstance(value, (list, tuple)):
            parts = [str(part).strip() for part in value if str(part).strip()]
        else:
            return value
        if len(parts) > MODEL_CHOICES_MAX:
            raise ValueError(
                f"MODEL_CHOICES takes at most {MODEL_CHOICES_MAX} entries, got {len(parts)}"
            )
        choices: list[ModelChoice] = []
        for part in parts:
            choice = parse_model_choice(part)
            if any(choice.id == other.id for other in choices):
                raise ValueError(f"MODEL_CHOICES lists {choice.id!r} twice")
            choices.append(choice)
        return tuple(choice.canonical() for choice in choices)

    @field_validator("BOARD_SYNC_TAGS", mode="before")
    @classmethod
    def _parse_board_sync_tags(cls, value):
        """A JSON object of board file name -> planner tag. Refused
        loudly rather than half-read: a board mapped to a misspelt tag
        would pair nothing and add every task with the right one as a
        new card. A name is a bare `.md` file name (vaultd's
        `task_boards` are at the vault's root); a tag is in the planner's
        normal form (lowercase, no `#`, no spaces), and no two boards
        share one."""
        if isinstance(value, str):
            try:
                value = json.loads(value) if value.strip() else {}
            except ValueError:
                raise ValueError("BOARD_SYNC_TAGS must be a JSON object") from None
        if not isinstance(value, dict):
            raise ValueError("BOARD_SYNC_TAGS must be a JSON object")
        out: dict[str, str] = {}
        for name, tag in value.items():
            if not (isinstance(name, str) and name.endswith(".md") and "/" not in name and "\\" not in name
                    and name.strip() == name and len(name) > 3):
                raise ValueError(f"BOARD_SYNC_TAGS: {name!r} is not a bare .md file name")
            if not (isinstance(tag, str) and re.fullmatch(r"[^\s#,A-ZА-ЯЁ]{1,40}", tag)):
                raise ValueError(f"BOARD_SYNC_TAGS: the tag for {name!r} is not a planner tag")
            if tag in out.values():
                raise ValueError(f"BOARD_SYNC_TAGS: tag {tag!r} is mapped twice")
            out[name] = tag
        return out

    @field_validator("BOARD_SYNC_COLLECTIONS", mode="before")
    @classmethod
    def _parse_board_sync_collections(cls, value):
        """A JSON object of board file name -> planner collection name,
        refused loudly like BOARD_SYNC_TAGS: a misspelt name would make a
        second collection beside the user's. A name is a bare `.md` file
        name; a collection name is one line of 1-100 characters with no
        space at either end, and no two boards share one (the planner
        matches collection names case-insensitively)."""
        if isinstance(value, str):
            try:
                value = json.loads(value) if value.strip() else {}
            except ValueError:
                raise ValueError("BOARD_SYNC_COLLECTIONS must be a JSON object") from None
        if not isinstance(value, dict):
            # pydantic reports a ValueError as a validation error.
            raise ValueError("BOARD_SYNC_COLLECTIONS must be a JSON object")  # noqa: TRY004
        out: dict[str, str] = {}
        seen: set[str] = set()
        for name, collection in value.items():
            if not (isinstance(name, str) and name.endswith(".md") and "/" not in name and "\\" not in name
                    and name.strip() == name and len(name) > 3):
                raise ValueError(f"BOARD_SYNC_COLLECTIONS: {name!r} is not a bare .md file name")
            if not (isinstance(collection, str) and 1 <= len(collection) <= 100 and collection.strip() == collection
                    and not any(c in collection for c in "\r\n\t")):
                raise ValueError(f"BOARD_SYNC_COLLECTIONS: the collection for {name!r} is not a collection name")
            if collection.casefold() in seen:
                raise ValueError(f"BOARD_SYNC_COLLECTIONS: collection {collection!r} is mapped twice")
            seen.add(collection.casefold())
            out[name] = collection
        return out

    @field_validator("BOARD_SYNC_CREATES_PER_PASS")
    @classmethod
    def _board_sync_creates_in_range(cls, value: int) -> int:
        if not 1 <= value <= 100:
            raise ValueError("BOARD_SYNC_CREATES_PER_PASS must be 1-100")
        return value

    @field_validator("NOTES_WINDOW_DAYS", "CLAUDE_LIBRARY_WINDOW_DAYS")
    @classmethod
    def _access_window_days_in_range(cls, value: int, info) -> int:
        if not 1 <= value <= 90:
            raise ValueError(f"{info.field_name} must be 1-90, got {value}")
        return value

    @field_validator("MEMORY_CANDIDATE_TTL_DAYS")
    @classmethod
    def _memory_candidate_ttl_in_range(cls, value: int, info) -> int:
        if not 1 <= value <= 14:
            raise ValueError(f"{info.field_name} must be 1-14, got {value}")
        return value

    @field_validator("MEMORY_CANDIDATE_MAX")
    @classmethod
    def _memory_candidate_max_in_range(cls, value: int, info) -> int:
        if not 1 <= value <= 10:
            raise ValueError(f"{info.field_name} must be 1-10, got {value}")
        return value

    @field_validator("SKILL_DRAFT_TTL_DAYS")
    @classmethod
    def _skill_draft_ttl_in_range(cls, value: int, info) -> int:
        if not 1 <= value <= 30:
            raise ValueError(f"{info.field_name} must be 1-30, got {value}")
        return value

    @field_validator("SKILLS_MAX_ACTIVE")
    @classmethod
    def _skills_max_active_in_range(cls, value: int, info) -> int:
        if not 1 <= value <= 50:
            raise ValueError(f"{info.field_name} must be 1-50, got {value}")
        return value

    @field_validator("RECALL_MAX_SCENES")
    @classmethod
    def _recall_max_scenes_in_range(cls, value: int, info) -> int:
        if not 1 <= value <= 10:
            raise ValueError(f"{info.field_name} must be 1-10, got {value}")
        return value

    @field_validator("ACCESS_WINDOW_REMIND_H")
    @classmethod
    def _access_window_remind_in_range(cls, value: int, info) -> int:
        if not 1 <= value <= 72:
            raise ValueError(f"{info.field_name} must be 1-72, got {value}")
        return value

    @field_validator("MODEL_CATALOG_TTL_H")
    @classmethod
    def _model_catalog_ttl_at_least_one(cls, value: int, info) -> int:
        # 0 would mean "never cache": every menu render would ask
        # OpenRouter.
        if value < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {value}")
        return value

    # --- 5a: voice, mood and nicknames (phase-5 plan section 2) ---
    # Paths are resolved against the repo root (app/core/prompt.py's
    # REPO_ROOT), not the process's cwd, so a deploy that starts the
    # bot from a different working directory still finds them.
    #
    # An empty NICKNAMES_FILE means nicknames are never used -- the
    # plan states this explicitly, and app/core/voice.py's loader
    # treats a file with no lines exactly like a file with none that
    # pass the comment/blank filter, so no separate flag is needed.
    NICKNAMES_FILE: str = "persona/nicknames.txt"
    # Share of persona replies that carry a nickname. 0 means never,
    # 1 means every reply that has one to give -- both ends are valid
    # configurations, not errors, so the validator only rejects outside
    # [0, 1].
    NICKNAME_RATE: float = 0.5
    VOICE_FILE: str = "persona/voice.md"
    # Phase 5 (spec 2026-09-25): which persona file the system prompt is
    # read from, relative to the repo root like VOICE_FILE. Swapping it
    # by env keeps a private overlay out of the default branch; the code
    # stays theme-agnostic either way.
    PERSONA_FILE: str = "persona/persona.md"
    # How many lines of voice.md app/core/voice.py samples per scene.
    # Capped at the file's own length there, so this number is a
    # ceiling, not a promise.
    VOICE_PER_SCENE: int = 4

    @field_validator("NICKNAME_RATE")
    @classmethod
    def _rate_in_unit_interval(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError(f"NICKNAME_RATE must be between 0 and 1, got {value}")
        return value

    @field_validator("VOICE_PER_SCENE")
    @classmethod
    def _voice_per_scene_non_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError(f"VOICE_PER_SCENE must be >= 0, got {value}")
        return value

    # --- 5b: the notebook (implementation plan §"Files") ---
    # Per-kind caps on *active* entries. All four validated >= 1: a cap
    # of 0 would mean "this kind can never hold an entry", which is a
    # different feature (turning a kind off) wearing a cap's clothes,
    # and app/core/notebook.py's per-kind cap assumes there is always
    # room for at least one entry once the oldest anchor-sourced one is
    # closed.
    NOTEBOOK_MAX_INTENTIONS: int = 4
    NOTEBOOK_MAX_OBSERVATIONS: int = 4
    NOTEBOOK_MAX_THREADS: int = 6
    # How long an open_thread may sit unresolved before the daily sweep
    # (app/core/notebook.py's run_notebook_expiry) closes it with
    # closed_by='expiry'. Intentions and observations have no TTL --
    # only a thread is "something to ask about later", which is exactly
    # the shape that goes stale.
    NOTEBOOK_THREAD_TTL_DAYS: int = 21

    @field_validator(
        "NOTEBOOK_MAX_INTENTIONS",
        "NOTEBOOK_MAX_OBSERVATIONS",
        "NOTEBOOK_MAX_THREADS",
        "NOTEBOOK_THREAD_TTL_DAYS",
    )
    @classmethod
    def _notebook_settings_at_least_one(cls, value: int, info) -> int:
        if value < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {value}")
        return value

    # --- 5c: standing orders (implementation plan §"Files") ---
    # ORDERS_MAX_ACTIVE caps how many active orders can exist at once
    # (checked on accept() and on /order); ORDERS_IN_CHECKIN_MAX caps how
    # many are asked about in a single check-in. Both >= 1 for the same
    # reason as the notebook caps above: 0 would be "the feature is off"
    # wearing a cap's clothes. The 7-day proposal expiry is a plain
    # constant (PROPOSAL_TTL_DAYS in app/core/orders.py), not a setting,
    # because the plan's config list does not name it.
    ORDERS_MAX_ACTIVE: int = 5
    ORDERS_IN_CHECKIN_MAX: int = 3

    # Phase 5 (spec 2026-09-25): the debt queue (app/core/obligations.py,
    # whose MAX_OPEN caps it at 5 open debts). DEBT_IN_PROMPT is how many
    # of the oldest the "## Долг" section shows.
    DEBT_IN_PROMPT: int = 3
    # Scarce attention (app/core/attention.py): after this many
    # in-character replies within a rolling hour, Anchor goes 'short'
    # for a deterministic LOW..HIGH minutes.
    MAX_SUBSTANTIVE_REPLIES: int = 12
    ATTENTION_SHORT_MIN_LOW: int = 20
    ATTENTION_SHORT_MIN_HIGH: int = 40

    @field_validator(
        "DEBT_IN_PROMPT",
        "MAX_SUBSTANTIVE_REPLIES",
        "ATTENTION_SHORT_MIN_LOW",
    )
    @classmethod
    def _phase5_counts_at_least_one(cls, value: int, info) -> int:
        if value < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {value}")
        return value

    @field_validator("ATTENTION_SHORT_MIN_HIGH")
    @classmethod
    def _attention_high_not_below_low(cls, value: int, info) -> int:
        low = info.data.get("ATTENTION_SHORT_MIN_LOW", 1)
        if value < low:
            raise ValueError(f"ATTENTION_SHORT_MIN_HIGH must be >= ATTENTION_SHORT_MIN_LOW ({low}), got {value}")
        return value

    @field_validator("ORDERS_MAX_ACTIVE", "ORDERS_IN_CHECKIN_MAX")
    @classmethod
    def _orders_settings_at_least_one(cls, value: int, info) -> int:
        if value < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {value}")
        return value

    # --- 5d: weekly review and persona amendments (implementation plan
    # §"Config") ---
    # ISO weekday (1=Monday .. 7=Sunday) the review is planned on, local
    # to user_state.timezone -- matches StandingOrder.weekday's own
    # convention rather than Python's Monday=0.
    REVIEW_DOW: int = 7
    REVIEW_TIME: datetime.time = datetime.time(19, 0)
    # The cap on `active` plus `trial` amendments together (plan's
    # "Adopt": "The cap counts active plus trial rows against
    # AMENDMENTS_MAX_ACTIVE"). >= 1 for the same reason as the notebook
    # and orders caps above: 0 would be "the feature is off" wearing a
    # cap's clothes.
    AMENDMENTS_MAX_ACTIVE: int = 10

    @field_validator("REVIEW_DOW")
    @classmethod
    def _review_dow_in_range(cls, value: int) -> int:
        if not 1 <= value <= 7:
            raise ValueError(f"REVIEW_DOW must be between 1 and 7, got {value}")
        return value

    @field_validator("AMENDMENTS_MAX_ACTIVE")
    @classmethod
    def _amendments_max_active_at_least_one(cls, value: int) -> int:
        if value < 1:
            raise ValueError(f"AMENDMENTS_MAX_ACTIVE must be >= 1, got {value}")
        return value

    # --- 5e: callbacks (phase-5 plan section 11a) ---
    # A candidate `event` memory must be at least this old before it is
    # eligible for "## Можно вспомнить" -- a callback to something the
    # user said an hour ago would read as the bot parroting the last
    # message back, not as it remembering. And it must not have been
    # used (delivered as a callback) in the last CALLBACK_UNUSED_DAYS,
    # so the same memory does not get recycled every few days. Both
    # >= 1 for the same reason as the notebook/orders/amendments caps
    # above: 0 would mean "any memory, however fresh, however recently
    # used", which is a different feature (no cooldown at all) wearing
    # a threshold's clothes.
    CALLBACK_MIN_AGE_DAYS: int = 7
    CALLBACK_UNUSED_DAYS: int = 14

    @field_validator("CALLBACK_MIN_AGE_DAYS", "CALLBACK_UNUSED_DAYS")
    @classmethod
    def _callback_settings_at_least_one(cls, value: int, info) -> int:
        if value < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {value}")
        return value

    # Silence longer than this closes the open scene and opens a new one
    # (phase-2 plan section 5).
    SCENE_IDLE_HOURS: int = 6

    # --- 2b: memory (phase-2 plan sections 2, 6, 7) ---
    # How many memories each in-character prompt may carry. The
    # retrieval *thresholds* are deliberately not here but in
    # app/core/memory.py -- a deploy should not be able to set the
    # dedupe cutoff to 0 and start duplicating every fact.
    #
    # MEMORY_PINNED_MAX is enforced on write as well as on render
    # (app/tg/memory.py): section 7 caps the render at 8, so silently
    # accepting a ninth pin would drop a memory the user explicitly
    # asked to always be remembered, with no feedback.
    MEMORY_PINNED_MAX: int = 8
    MEMORY_RETRIEVED_MAX: int = 6

    # --- 2c: the post-turn extractor (phase-2 plan sections 2 and 8) ---
    # Confidence at or above which an extracted identity/preference/event
    # memory is written without asking. Rule memories are never
    # auto-written at any confidence -- they become proposals.
    MEMORY_AUTOWRITE_MIN_CONF: float = 0.8
    # Whether to send a strict json_schema response_format on extractor
    # calls. OpenRouter reports Cydonia's provider supports it, but that
    # is a declared capability, not a verified one. Turning this off
    # falls back to asking for JSON in the prompt alone; app/core/
    # extract.py parses and validates identically either way, so this
    # changes how often the model returns something usable, never
    # whether bad output could be applied.
    LLM_STRUCTURED_OUTPUTS: bool = True

    # --- 2e: the welfare check (phase-2 plan sections 2 and 10) ---
    # Confidence at or above which a `real` verdict drops the persona.
    # 0.6 is deliberately low: the classifier prompt already tells the
    # model to choose `real` when torn, and the cost of a false positive
    # (a warm out-of-character message the user waves away with a
    # button) is far smaller than the cost of a false negative.
    WELFARE_MIN_CONF: float = 0.6
    # The classifier runs beside the main generation, so this is the
    # extra latency ceiling it can add, not a total. On timeout the
    # normal reply goes out -- the check fails open for chat.
    WELFARE_TIMEOUT_SECONDS: float = 8.0
    # The welfare shadow (app/core/welfare_shadow.py): a typed-decision
    # model asked the same question beside the classifier, on the same
    # turns, recorded for comparison and never acted on. Empty is off:
    # no call, no row. "typesafe/jev-1.14" is the model it was written
    # for (OpenRouter's Decisions API; zdr is always required). Turning
    # it on sends the classifier's input -- the last few in-character
    # messages -- to one more vendor, which is why it is off by default.
    WELFARE_SHADOW_MODEL: str = ""
    # Shorter than WELFARE_TIMEOUT_SECONDS: the shadow joins the same
    # gather as the reply, and a comparison must never be what a turn
    # waits on. Jev's vendor-reported latency is 70-500 ms.
    WELFARE_SHADOW_TIMEOUT_SECONDS: float = 3.0

    # --- 3a: proactive outbound (phase-3 plan section 2) ---
    # The global kill switch. False stops every unsolicited message at
    # the first gate check (app/core/outbound_gate.py), planning
    # included, without touching any other setting -- so turning the
    # whole feature off is one env var and a restart, not a rollback.
    OUTBOUND_ENABLED: bool = True

    # The two fixed intents. Wall-clock times in user_state.timezone,
    # not UTC: 09:00 means what the user's phone says, on both DST days.
    MORNING_TIME: datetime.time = datetime.time(9, 0)
    EVENING_TIME: datetime.time = datetime.time(22, 0)
    # How late a fixed intent may still fire -- after a redeploy, a
    # crash, or a /quiet that expires mid-morning. The evening nag's
    # effective window is shorter: it is clamped to QUIET_START, since
    # a nag that arrives during quiet hours is exactly what quiet hours
    # are for (plan section 2).
    SEND_GRACE_MIN: int = 180

    # Quiet hours, local wall clock, wrapping past midnight. Compared
    # as clock faces rather than instants (see app/core/clock.py's
    # within_window) -- "nothing after half ten at night" is a
    # statement about the user's clock, and stays true across DST with
    # no special handling.
    QUIET_START: datetime.time = datetime.time(22, 30)
    QUIET_END: datetime.time = datetime.time(8, 0)

    # The budget: at most this many unsolicited messages per local day,
    # all kinds together.
    MAX_UNSOLICITED_PER_DAY: int = 3
    # If the last unsolicited message is still unanswered, wait at
    # least this long before sending another.
    MIN_GAP_UNANSWERED_H: int = 8
    # After this many unanswered in a row, go silent until the user
    # writes -- fixed intents included (plan section 11). With
    # MAX_UNSOLICITED_PER_DAY at 3 this is roughly one day of being
    # ignored, which is the intent: the bot notices and stops.
    MAX_IGNORED_IN_ROW: int = 3
    # Silence longer than this, with focus on, earns one calm nudge.
    SILENCE_NUDGE_H: int = 48

    # Local hours at which the optional tick is *considered*. Being in
    # this list buys a model call to decide, not a message.
    # NoDecode because pydantic-settings JSON-decodes any complex-typed
    # env value *before* field validators run, so without it
    # `TICK_HOURS=10,12,14` dies in json.loads and the validator below
    # never sees the string.
    TICK_HOURS: Annotated[tuple[int, ...], NoDecode] = (10, 12, 14, 16, 18, 20)
    TICK_MAX_PER_DAY: int = 1
    # The user wrote this recently -> there is nothing to re-open.
    TICK_SKIP_IF_ACTIVE_H: int = 2

    # Planned sends are scattered across this many minutes so the bot
    # does not arrive at exactly 09:00:00 every single day. Set to 0
    # for manual phone testing, where predictability beats texture.
    JITTER_MAX_MIN: int = 15

    # After a welfare trigger, the two discretionary kinds (silence,
    # tick) stay off this long. Morning and evening are part of the
    # agreed routine and resume with the persona.
    WELFARE_COOLDOWN_H: int = 24
    # The ceiling on a single /quiet, so a fat-fingered "/quiet 30d"
    # cannot mute the bot for a month.
    QUIET_MAX_DAYS: int = 7
    # How long a /menu text prompt («✏️ Запомнить», «✏️ Часовой пояс»,
    # ...) waits for its one reply (app/core/menu_prompt.py). Past this,
    # the next message is ordinary chat again: a prompt the user walked
    # away from must not swallow tomorrow's first line as a command.
    MENU_PROMPT_TTL_MIN: int = 10

    @field_validator("MENU_PROMPT_TTL_MIN")
    @classmethod
    def _menu_prompt_ttl_at_least_one(cls, value: int, info) -> int:
        # 0 would mean "every prompt is already expired": the button
        # would ask for text and then treat the answer as chat.
        if value < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {value}")
        return value

    # --- 4a: the research loop (phase-4 plan section 3) ---
    #
    # The master switch. Everything in phase 4 no-ops when it is false,
    # and it stays false through milestones 4a-4c: the tables, the
    # fetcher and the commands all ship dark and get flipped on once
    # 4d's eval cases pass.
    RESEARCH_ENABLED: bool = False

    # Two quotas, because the two commands cost differently. A /study
    # job is one or two search calls plus two distills; a /read is a
    # single distill on a page the user already chose.
    RESEARCH_JOBS_PER_DAY: int = 1
    RESEARCH_READS_PER_DAY: int = 3
    # `/interests run` researches one saved topic on demand. It has its
    # own daily quota so the shared /study slot above (/study, idle
    # research, lens taps) is not spent by it; the money caps still apply.
    RESEARCH_MANUAL_PER_DAY: int = 3
    # `/interests suggest`: the model proposes research topics, and a
    # topic exists only after a tap on a suggestion's button
    # (app/research/suggest.py; docs/decisions.md, "Suggested interest
    # topics"). It lives under RESEARCH_ENABLED -- there is no switch of
    # its own -- and its lens input under the lens switches already in
    # place.
    #
    # Manual batches per local day. The weekly idle batch is not counted
    # (it has its own gate), and a manual batch pushes the next weekly
    # one back.
    INTEREST_SUGGEST_PER_DAY: int = 2
    # The most suggestions one batch may hold, whatever the model returns.
    INTEREST_SUGGEST_MAX: int = 5
    # The cap on the lens note titles and summaries sent with the call,
    # only while the lens is active (the garden sends the same material
    # to the same provider).
    INTEREST_SUGGEST_MAX_CHARS: int = 6000
    # The suggestion call's model; "" means LLM_MODEL_SAFETY. Its own
    # setting for the reason GARDEN_MODEL is: a reply this long does not
    # fit the safety provider's shared cap, so the call builds its own
    # provider (the lens garden's shape).
    INTEREST_SUGGEST_MODEL: str = ""
    # The research role's model (/study, /read, /interests run, idle
    # research, lens research and its query); "" means LLM_MODEL_SAFETY.
    # Its own role so research can move (to the Claude subscription, say)
    # without moving the welfare classifier, which shares the safety
    # model and must answer within seconds.
    RESEARCH_MODEL: str = ""
    # The deep role's model: the heavy idle and weekly work that reads a
    # whole week and writes back at length -- the idle reflect and its
    # lens round, the weekly review (scheduled and /review) and its lens
    # round, and skill drafting. "" means LLM_MODEL_SAFETY. Its own role
    # for the reason RESEARCH_MODEL has one: it may move (to the Claude
    # subscription, say) while the welfare classifier stays put.
    DEEP_MODEL: str = ""
    # Output cap for that call: five suggestions with their one-line
    # reasons are a few hundred tokens of Russian JSON; the cap leaves
    # room for eight.
    INTEREST_SUGGEST_MAX_TOKENS: int = 1200
    # One unasked batch a week, an idle job (kind `interest_suggest`) in
    # the lens garden's shape: it writes, and a worker hook sends when
    # `may_report_now` allows. Also needs RESEARCH_ENABLED and
    # IDLE_ENABLED; off, only `/interests suggest` makes batches.
    INTEREST_SUGGEST_WEEKLY: bool = True
    # Per /study job. A search that finds nothing gets one reformulation
    # (plan section 6), so the floor for a useful job is 2.
    RESEARCH_MAX_SEARCHES: int = 4
    # Pages fetched per /study job. Two clips at ~5k input tokens each
    # is the bulk of a job's cost.
    RESEARCH_MAX_PINS: int = 2
    # Per job, and additionally counted against DAILY_USD_CAP -- a job
    # that hits either one stops and keeps the cards it already made
    # (plan section 12).
    RESEARCH_JOB_USD_CAP: float = 0.10

    RESEARCH_CARDS_MIN: int = 3
    RESEARCH_CARDS_MAX: int = 6
    # A distill's own output cap. It runs on the safety provider, whose
    # shared LLM_SAFETY_MAX_TOKENS (400) fits about two cards: a reply of
    # three to six was cut off mid-JSON, failed to parse, and every job
    # finished `done` with zero cards. Six cards at their length limits
    # are ~1300 tokens of Russian JSON. A lens research's cross-check
    # (app/research/crosscheck.py: six verdicts with their quotes) runs
    # at the same cap.
    RESEARCH_DISTILL_MAX_TOKENS: int = 2000
    # A pending card is a question waiting for an answer. After two
    # weeks the answer is "no" by default: the sweep marks it expired
    # rather than leaving /notes to accumulate forever.
    RESEARCH_CARD_TTL_DAYS: int = 14
    # Adopted techniques injected per turn. Kept small on purpose --
    # these compete with retrieved memories for the same attention, and
    # the persona is not a reference manual.
    RESEARCH_TECHNIQUES_IN_PROMPT: int = 2

    # --- /web: a question answered from the open web (docs/decisions.md S2) ---
    #
    # The research pipeline with a question instead of a topic: one
    # search on the research role, up to two pages of any public site
    # read by our own fetcher (as /read reads, so the address and robots
    # rules still hold), and a short answer whose every sentence quotes
    # its page. Also needs RESEARCH_ENABLED. Off by default.
    WEB_SEARCH_ENABLED: bool = False
    # Questions per local day, its own allowance beside /study's and
    # /read's: a /web is a search, two fetches and one distill.
    WEB_SEARCH_PER_DAY: int = 5
    # Chat may start the same search on its own (app/core/web_auto.py):
    # a detector on the research role reads the latest message alone and
    # says whether it asks for something to look up, and with what
    # query. The answer comes as its own «🔎» message after the reply;
    # the persona never sees it and never gets a tool. Needs the two
    # switches above too. Off by default.
    WEB_AUTO_ENABLED: bool = False
    # Searches chat may start per local day, apart from /web's allowance.
    WEB_AUTO_PER_DAY: int = 3
    # The detector's own calls per local day. A call that decides "no
    # search" spends no WEB_AUTO_PER_DAY, so this is what bounds them; on
    # the Claude subscription they also stop at half its daily cap.
    WEB_AUTO_DETECT_PER_DAY: int = 20

    # --- Grok access (docs/grok-access.md) ---
    #
    # Opt-in read access for an outside assistant (grok.com's custom MCP
    # connector). Ships off: with this false the /mcp route does not
    # exist and /grok refuses. Even when on, nothing is readable until
    # the user presses [Разрешить] on a /grok grant, and every grant
    # expires on its own.
    GROK_ACCESS_ENABLED: bool = False
    # The ceiling on one grant's lifetime, whatever the keyboard offers.
    GROK_GRANT_MAX_HOURS: int = 168
    # Per grant, a sliding one-minute window on the MCP endpoint.
    GROK_MAX_CALLS_PER_MINUTE: int = 30

    # --- Claude access (docs/claude-connector.md) ---
    #
    # Read access for claude.ai through a custom connector with OAuth,
    # approved by typing a code into Telegram. Ships off: with this
    # false, /mcp/claude, /oauth/* and the well-known routes do not
    # exist, /claude refuses, and startup revokes every connection, so
    # turning it back on never revives an old token. Even when on,
    # nothing is readable outside a window opened with /claude.
    # Lifetimes, caps and the accepted client are constants in
    # app/web/oauth_store.py, not settings.
    CLAUDE_ACCESS_ENABLED: bool = False
    # The ceiling on one window; /claude offers 1 h and 24 h.
    CLAUDE_WINDOW_MAX_HOURS: int = 24
    # Per connection, a sliding one-minute window on /mcp/claude.
    CLAUDE_MAX_CALLS_PER_MINUTE: int = 30

    # --- CW1: the code window (anchor-code-window-plan.md section 4.1) ---
    #
    # Claude Code reads vault notes over HTTPS, only inside a window the
    # user opens with `/vault code on` and confirms on a card. Ships off:
    # with this false the `/code/v1` routes do not exist and `/vault code`
    # says so. Needs MODE=webhook, an https PUBLIC_URL and a VAULT_MODE
    # other than `off` (check_runtime_settings), and vaultd's own
    # VAULT_CODE_ACCESS: two switches and a window.
    CODE_ACCESS_ENABLED: bool = False
    # The lower-case hex sha256 of the token Claude Code presents as
    # `Authorization: Bearer <token>` (`secrets.token_urlsafe(32)` or
    # longer). The token itself never reaches the bot's environment.
    CODE_ACCESS_TOKEN_SHA256: str = ""
    # File reads one window may serve; above it `/code/v1/file` answers
    # 429 until the window closes. 1 to 20000.
    CODE_FILES_PER_WINDOW: int = 2000

    # Access windows (docs/decisions.md, "Access windows for notes and
    # the library"): `/vault notes on` and `/claude library on` open for
    # this many days, 1 to 90, and lapse as `off` does. A reminder with
    # «Продлить» goes out ACCESS_WINDOW_REMIND_H hours (1 to 72) before.
    NOTES_WINDOW_DAYS: int = 14
    CLAUDE_LIBRARY_WINDOW_DAYS: int = 14
    ACCESS_WINDOW_REMIND_H: int = 24

    # R1, recall (anchor-recall-skills-plan.md section 3): `/find` over
    # the user's own past dialogs, full-text, Telegram only. The results
    # go to the user and never into a prompt. RECALL_MAX_SCENES (1-10)
    # caps how many conversations one reply lists.
    RECALL_ENABLED: bool = False
    RECALL_MAX_SCENES: int = 5

    # R2, memory confirmation (anchor-recall-skills-plan.md section 4):
    # shows «Спрашивать перед записью» in /menu -> Память. With it on,
    # the extractor's facts wait for a daily card instead of being
    # written. Pending ones expire after MEMORY_CANDIDATE_TTL_DAYS (1-14);
    # at most MEMORY_CANDIDATE_MAX (1-10) wait at once, the oldest
    # expiring first.
    MEMORY_CONFIRM_ENABLED: bool = False
    MEMORY_CANDIDATE_TTL_DAYS: int = 3
    MEMORY_CANDIDATE_MAX: int = 10

    # R3, skills (anchor-recall-skills-plan.md section 5): the weekly
    # `skill_draft` idle kind drafts at most two methods that seem to
    # help you, each as a card you adopt, edit or decline; adopted ones
    # are `technique` memories with source 'skill'. Needs IDLE_ENABLED
    # for the drafting (the idle gate's row 1); /skills works without
    # it. A card nobody answers expires after SKILL_DRAFT_TTL_DAYS
    # (1-30); at most SKILLS_MAX_ACTIVE (1-50) skills are active, and
    # adopting one more retires the least recently used unpinned one.
    SKILLS_ENABLED: bool = False
    SKILL_DRAFT_TTL_DAYS: int = 7
    SKILLS_MAX_ACTIVE: int = 12

    # The three /study packets. Comma-separated domains, parsed by the
    # validator below. GUIDES ships empty and /study guides refuses
    # until it is set -- picking those domains is the user's call, not a
    # default we invent.
    PACKET_FORUMS: Annotated[tuple[str, ...], NoDecode] = ("reddit.com",)
    PACKET_REF: Annotated[tuple[str, ...], NoDecode] = (
        "ru.wikipedia.org",
        "fr.wikipedia.org",
        "en.wikipedia.org",
    )
    PACKET_GUIDES: Annotated[tuple[str, ...], NoDecode] = ()
    # Packet sites that grow, the owner approving every one
    # (app/core/packets.py; docs/decisions.md, "Packet sites the owner
    # approves"). With it on, each of the three packets above is its env
    # list plus the sites added in /menu or the Mini App, minus the ones
    # removed there; the domains a search returned off the list are kept
    # as candidates, and «Подобрать сайты» asks the research model for
    # more. Nothing is ever added without a tap. Off, every packet is
    # exactly its env list again, whatever is stored: a clean rollback.
    # Needs RESEARCH_ENABLED.
    RESEARCH_SOURCES_ENABLED: bool = False
    # Lens L4 (anchor-lens-plan.md section 9; the L4 spec section 3):
    # the only domains a gap-seeded lens research may read. Its own
    # packet, so philosophy sources never widen /study's, and not one of
    # /study's names (`/study lens` stays refused: jobs.PACKETS). At
    # most 12 domains. `archive.org` is left out of the plan's list on
    # purpose (owner amendment (a)): `domain_matches` accepts
    # subdomains, so it would admit `web.archive.org`, which serves a
    # copy of any site. Empty turns lens research off.
    PACKET_LENS: Annotated[tuple[str, ...], NoDecode] = (
        "plato.stanford.edu",
        "iep.utm.edu",
        "philpapers.org",
        "arxiv.org",
        "en.wikipedia.org",
        "pangaro.com",
        "asc-cybernetics.org",
    )

    # Fetcher limits (plan section 5). These are the numbers
    # app/research/fetch.py enforces; it takes them as arguments rather
    # than reading Settings, so the whole module stays testable without
    # an environment.
    FETCH_TIMEOUT_S: float = 10.0
    FETCH_MAX_BYTES: int = 2_000_000
    FETCH_MAX_REDIRECTS: int = 3
    # Characters of extracted text passed to distill. Roughly 5k tokens
    # of Russian, which is the input side of the cost estimate in plan
    # section 13.
    FETCH_MAX_CHARS: int = 15_000
    # Honest and identifiable, with no browser string anywhere in it.
    # Plan section 5.9 forbids spoofing this when a site blocks us.
    FETCH_USER_AGENT: str = (
        "AnchorBot/1.0 (personal, single-user; contact via repo owner)"
    )

    # --- web-chat plan track 2: the browser front end -------------------
    #
    # Default False, and nothing else about this section takes effect
    # until it is true -- app/main.py only builds the WebHub, the web
    # sink Bot and setup_web()'s routes when WEB_UI_ENABLED is set, so a
    # deploy that never opts in behaves exactly as it did before this
    # feature existed (design section 9).
    WEB_UI_ENABLED: bool = False
    # scrypt$17$8$1$<salt_b64>$<hash_b64>, generated by
    # `uv run python scripts/web_passphrase.py`. Required, and format-
    # checked against _PASSPHRASE_HASH_RE, only when WEB_UI_ENABLED is
    # true -- check_runtime_settings below never echoes the value,
    # matching TELEGRAM_SECRET_TOKEN's own discipline.
    WEB_PASSPHRASE_HASH: str = ""
    # Idle timeout and absolute ceiling for a web_session row
    # (app/web/auth.py). Both server-enforced at request time, not by a
    # database CHECK -- see app/db/models.py's WebSession docstring for
    # why a CHECK constraint cannot express "relative to now".
    WEB_SESSION_IDLE_HOURS: int = 72
    WEB_SESSION_MAX_DAYS: int = 14
    # TTL for the Telegram-delivered login code (design section 4).
    WEB_LOGIN_CODE_TTL_S: int = 300
    # The Telegram Mini App (docs/miniapp/README.md): GET /app, signed in
    # by Telegram's initData instead of passphrase + code, plus the chat's
    # menu button that opens it. Needs WEB_UI_ENABLED (it is the same
    # server and the same /api). Off by default.
    MINIAPP_ENABLED: bool = False
    # How old an initData may be when it is exchanged for a session. It
    # is minted when the Mini App opens, and the exchange happens at once,
    # so an hour is generous; Telegram's docs leave the number to us.
    MINIAPP_AUTH_MAX_AGE_S: int = 3600
    # --- planner P2: read path + OAuth link -----------------------------
    #
    # The master switch. False (the default) keeps every planner code
    # path dark -- no job kind is dispatched, no command does anything
    # but say "off", and build_now_block(planner=None) stays
    # byte-identical to today (app/core/prompt.py). Off through this
    # milestone's ship the same way RESEARCH_ENABLED was through 4a-4c.
    PLANNER_ENABLED: bool = False
    # The planner's MCP endpoint, e.g. https://planner.example.com/api/mcp.
    PLANNER_MCP_URL: str = ""
    # The planner's Supabase project URL. Its OAuth authorization server
    # is `${PLANNER_SUPABASE_URL}/auth/v1` (see app/planner/auth.py,
    # matching lib/mcp/env.ts's getSupabaseAuthIssuer() in the planner
    # repo) -- Anchor discovers the actual authorize/token endpoints
    # from that issuer's RFC 8414 metadata rather than guessing paths.
    PLANNER_SUPABASE_URL: str = ""
    # A public OAuth client id registered against the planner's Supabase
    # project (dynamic client registration, done once, out of band --
    # see docs/README for the exact steps). PKCE-only; no client secret.
    PLANNER_OAUTH_CLIENT_ID: str = ""
    # Anchor's own callback: https://<railway-host>/planner/oauth/callback.
    # Its host must be added, in full, to the planner's
    # MCP_ALLOWED_REDIRECT_HOSTS -- a bare "up.railway.app" there would
    # allow any Railway app (design review, table 1).
    PLANNER_OAUTH_REDIRECT_URI: str = ""
    # The planner Supabase project's public anon (publishable) key: not a
    # secret, it ships in the planner's own browser bundle. Needed only
    # by `POST /planner/board-sync` (app/web/board_sync_trigger.py), the
    # planner's "Sync with Obsidian" button, which sends it as `apikey`
    # to `${PLANNER_SUPABASE_URL}/auth/v1/user` to check the forwarded
    # user token. Empty: that endpoint is a 404 and nothing else changes.
    PLANNER_SUPABASE_ANON_KEY: str = ""
    # A snapshot older than this is treated as absent by
    # app/planner/snapshot.py's render_lines() -- the plan section
    # "degradation" requirement is that the plan section of the now-
    # block simply disappears rather than showing stale data.
    PLANNER_SNAPSHOT_MAX_AGE_MIN: int = 30
    # How often the heartbeat re-queues PLANNER_SYNC, in minutes (plus
    # one extra run ~10 minutes before MORNING_TIME, so the morning
    # message reflects a fresh agenda -- app/core/scheduler.py's
    # maybe_enqueue_planner_sync).
    PLANNER_SYNC_EVERY_MIN: int = 15
    # P3: items Anchor creates on the planner are private by default,
    # so they do not appear on the partner's calendar without opt-in
    # (design review, your decision in section 0). Read now so the
    # setting exists ahead of the write path that consumes it.
    PLANNER_WRITE_PRIVATE: bool = True
    # P4: writes proposed from ordinary chat, behind their own flag.
    # False until 4d-equivalent evals exist for this feature.
    PLANNER_INTENT: bool = False
    # P4: the safety-model intent call runs beside welfare.classify in
    # the same asyncio.gather (app/core/turn.py), so it shares that
    # call's fail-open discipline -- same shape as WELFARE_TIMEOUT_SECONDS.
    PLANNER_INTENT_TIMEOUT_SECONDS: float = 8.0
    # P3: a daily ceiling on planner writes, independent of DAILY_USD_CAP
    # -- a loop that kept proposing writes would otherwise be bounded
    # only by spend, and a stray planner_action is a calendar entry, not
    # a few cents.
    PLANNER_MAX_WRITES_PER_DAY: int = 20
    # A pending planner_action (a /task, /event or chat-proposed card
    # nobody has tapped) older than this is expired rather than shown
    # forever: without a cutoff, a card from weeks ago could still be
    # accepted and write an event in the past (design review finding 10).
    PLANNER_PENDING_TTL_HOURS: int = 24
    # Anchor plan, "Anchor" section: gates both the one extra
    # `get_health` MCP call each PLANNER_SYNC makes and the one health
    # line render_lines() adds to the now-block. Off by default --
    # sleep and heart metrics reach OpenRouter only when this is true
    # (README privacy note), same discipline as every other planner flag.
    PLANNER_HEALTH: bool = False
    # Flows: gates the one extra best-effort `get_flows` MCP call each
    # PLANNER_SYNC makes, the one «Требует внимания» line render_lines()
    # adds to the now-block, the `/flows` command and its /menu button.
    # Only has effect while PLANNER_ENABLED is true. Off by default --
    # with it on, the titles of your own top attention tasks are cached
    # in the planner snapshot and reach OpenRouter as part of that line
    # (README privacy note), same as agenda task titles already do.
    PLANNER_FLOWS: bool = False
    # Board sync (app/planner/board_job.py, docs/decisions.md "Board
    # sync"): keeps the user's Kanban Starlane boards in the vault and the
    # planner's tasks with the board's tag in step, both ways, in the
    # background -- a job after each successful PLANNER_SYNC, at most once
    # per 15 minutes. Needs PLANNER_ENABLED, an active planner link and a
    # VAULT_MODE other than `off`; the boards themselves must be named
    # under `task_boards` in `Anchor/settings.md`. Off by default: with it
    # on, card titles go to the planner and task titles into the board
    # files (README privacy note). `/boards preview` works with it off.
    BOARD_SYNC_ENABLED: bool = False
    # Board file name (as in `task_boards`) -> planner tag, as JSON. A
    # board vaultd reports with no entry here is left alone.
    BOARD_SYNC_TAGS: Annotated[dict[str, str], NoDecode] = {
        "Work tasks.md": "work",
        "General tasks.md": "general",
    }
    # Board file name -> the planner collection its tasks live in, as JSON
    # (docs/decisions.md, "Collection per board and columns by name"): found
    # by name, or made from the board's lanes, and a card's lane carried to
    # the column of the same name. A board with no entry keeps its tasks in
    # no collection, as before.
    BOARD_SYNC_COLLECTIONS: Annotated[dict[str, str], NoDecode] = {
        "Work tasks.md": "Work tasks",
        "General tasks.md": "General tasks",
    }
    # Planner creates per pass (new cards); the rest wait for the next.
    BOARD_SYNC_CREATES_PER_PASS: int = 20
    # A board edited less than this many seconds ago is not written to:
    # the user may still be editing it (Obsidian Sync and Kanban Starlane
    # would race the bot's write). Its changes still reach the planner.
    BOARD_SYNC_QUIET_S: int = 180
    # --- 8a: the vault (phase-8 plan section 3) ---
    #
    # The kill switch, staged per milestone: off -> status -> mirror ->
    # sync. `off` means nothing reads or writes the vault. 8a implements
    # `status` only; `mirror` and `sync` are accepted so a config set
    # ahead of a deploy cannot take chat down, and until 8b/8c they do
    # exactly what `status` does (docs/decisions.md). The plan's other
    # VAULT_* settings arrive with the milestones that read them.
    VAULT_MODE: str = "off"
    # The vault service on Railway's private network. Validated in
    # check_runtime_settings, never echoed: a public URL here would send
    # the token across the internet.
    VAULT_URL: str = "http://vault.railway.internal:8080"
    # At least 32 random characters, the same value on the vault
    # service. The only vault credential the bot ever holds; the
    # Obsidian ones live on the vault service alone.
    VAULT_API_TOKEN: str = ""
    # 8b: PUTs and DELETEs per sync pass. Bootstrap and backfill are
    # paced, not bursted: a first enable with 400 facts takes eight
    # passes (minutes), and Sync uploads a trickle rather than a flood.
    VAULT_MAX_WRITES_PER_PASS: int = 50
    # 8e (8e plan section 6): declared and validated here, read by 8d.
    # Notes are indexed and retrieved per class, each behind its own
    # switch and cap, and only while user_state.notes_consent is on.
    # They replace the phase-8 plan's VAULT_NOTES_ENABLED/_IN_PROMPT.
    # Rollout flips knowledge first and personal later, separately.
    VAULT_KNOWLEDGE_ENABLED: bool = False
    VAULT_PERSONAL_ENABLED: bool = False
    # Footer link pruning (vaultd/vaultd/prune.py, app/tg/graph.py): a
    # weekly dry run sent to Telegram as a report; nothing is edited
    # until /graph apply. Needs a VAULT_MODE other than `off`.
    # GRAPH_PRUNE_WEEKDAY is 0 (Monday) to 6 (Sunday), local time,
    # at GRAPH_PRUNE_TIME (app/core/scheduler.py).
    GRAPH_PRUNE_ENABLED: bool = True
    GRAPH_PRUNE_WEEKDAY: int = 6
    VAULT_KNOWLEDGE_IN_PROMPT: int = 2
    VAULT_PERSONAL_IN_PROMPT: int = 2
    # --- L1: the lens (anchor-lens-plan.md sections 3, 5 and 11) ---
    #
    # A third switch on top of notes consent and VAULT_KNOWLEDGE_ENABLED:
    # while all three are on, the sync pass keeps every lens note whole
    # in `lens_note` (app/vault/lens.py), where Claude Code can read it
    # through the `anchor_lens` role. Off deletes those rows on the next
    # pass. Lens notes are still indexed as knowledge either way -- lens
    # is a kind of knowledge for every existing consumer.
    LENS_ENABLED: bool = False
    # Plan section 7: over this many lens notes the selector (L2) does
    # not use the lens at all rather than silently dropping notes. In L1
    # only /lens reads it, to warn.
    LENS_CATALOG_MAX_NOTES: int = 300
    # --- L2: the weekly review's lens round (plan section 7) ---
    #
    # The most notes one round may carry into the grounding call, and
    # the most characters of their bodies together. Notes are kept in
    # the selector's order until either is reached; a note that would
    # overflow the budget ends the list (app/core/lens_review.py).
    LENS_ROUND_MAX_NOTES: int = 6
    LENS_ROUND_MAX_CHARS: int = 24000
    # --- L3: the lens garden (plan section 8) ---
    #
    # The weekly idle job that looks for gaps in how the lens is
    # organised (app/core/idle/lens_garden.py), its Obsidian report and
    # its Telegram message. A fourth switch on top of LENS_ENABLED,
    # VAULT_KNOWLEDGE_ENABLED and a syncing VAULT_MODE: it gates L3's
    # weekly model spend and messages on a lens that is already on for
    # L2. Flip it after vaultd writes `Anchor/Reports/`.
    LENS_GARDEN_ENABLED: bool = False
    # The garden's own output cap. It builds its own provider on
    # LLM_MODEL_SAFETY, whose shared cap (LLM_SAFETY_MAX_TOKENS, 400)
    # would truncate ten gaps of Russian JSON. 2000 was too few for a
    # lens of ~90 notes: the first real run's reply was cut off.
    GARDEN_MAX_TOKENS: int = 4000
    # The garden's model; "" means LLM_MODEL_SAFETY. Its own setting
    # because the first real runs on gemini-2.5-flash-lite stopped
    # mid-reply with finish_reason `error`, every time, on a lens of ~90
    # notes: this moves the garden alone, not every safety call. A model
    # other than the three priced ones is billed at the vendor-reported
    # cost, else at the main model's prices (app/core/spend.py).
    GARDEN_MODEL: str = ""
    # --- L6a: the garden's «применить» (docs/decisions.md, L6a) ---
    #
    # Under an open `link` gap, «применить» has the garden's model write
    # one line on why the two lens notes connect (app/core/lens_assist.py,
    # on GARDEN_MODEL, with the two notes' text as its input), and «Да,
    # записать» on the card that follows writes it into both notes as a
    # sentence with the link inside, placed by the vault's link grammar
    # (a paragraph at the end of the text, or under «## Мостики» when the
    # notes' domains differ), through the vault service (`POST
    # /v1/echo/links`, which needs VAULT_LENS_LINKS on there). A fifth switch on top of
    # LENS_GARDEN_ENABLED: it is the first time Echo edits a lens note,
    # and the first time lens bodies go to the garden's model. At most
    # LENS_APPLY_PER_DAY lines a day (the user's local day).
    LENS_APPLY_ENABLED: bool = False
    LENS_APPLY_PER_DAY: int = 5
    # «Набросать» under an open `missing_note` gap: the same model drafts
    # a short knowledge note on the missing title from the lens notes
    # that mention it (their text is the input, at most
    # LENS_ROUND_MAX_CHARS in all), and «в Inbox» on the preview that
    # follows writes it into the vault's inbox, as a research's «в Inbox»
    # does (`PUT /v1/echo/inbox`). At most LENS_DRAFT_PER_DAY a day: the
    # inbox's own cap in the vault service (20 a day) is shared with
    # /study adoptions.
    LENS_DRAFT_ENABLED: bool = False
    LENS_DRAFT_PER_DAY: int = 3
    # --- L5: the lens in idle reflect (plan sections 7 and 10; the L5
    # spec section 3) ---
    #
    # A second switch on top of LENS_ENABLED, like L3's garden switch:
    # while both are on, the idle reflect picks lens notes for its draft
    # and may rephrase its open threads on them (app/core/idle/
    # reflect_lens.py). This is the first path by which lens ideas reach
    # chat -- through notebook entries in the persona prompt -- so it
    # ships off and is flipped on its own. Off, reflect makes its one
    # call exactly as before and records no round. Turning it off leaves
    # entries already grounded in place; threads expire on their TTL.
    LENS_REFLECT_ENABLED: bool = False

    @field_validator("PACKET_FORUMS", "PACKET_REF", "PACKET_GUIDES", "PACKET_LENS", mode="before")
    @classmethod
    def _parse_packet(cls, value):
        """Accept "a.com,b.com" from the environment, and refuse junk loudly.

        Same NoDecode problem as TICK_HOURS: pydantic-settings wants
        JSON list syntax for a tuple-typed field read from env, and the
        plan writes these as bare comma-separated domains.

        Lowercased and deduped, order preserved, because
        app/research/addresses.py compares against these case-
        insensitively and a duplicate would silently shrink the packet.
        A scheme or a path in a packet entry is refused rather than
        stripped: `https://reddit.com/r/x` in a packet means somebody
        expected path filtering, and quietly turning it into
        `reddit.com` would admit the whole site instead.
        """
        if isinstance(value, str):
            parts = [part.strip() for part in value.split(",") if part.strip()]
        elif isinstance(value, (list, tuple)):
            parts = [str(part).strip() for part in value if str(part).strip()]
        else:
            return value
        domains: list[str] = []
        for part in parts:
            domain = normalize_packet_domain(part)
            if domain not in domains:
                domains.append(domain)
        return tuple(domains)

    @field_validator("PACKET_GUIDES")
    @classmethod
    def _cap_guides(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Plan section 3 caps this packet at five domains.

        Only this one: forums and ref are fixed lists this repo chose,
        while guides is the open slot the user fills, and an open slot
        with no ceiling is how a packet becomes "the web".
        """
        if len(value) > 5:
            raise ValueError(f"PACKET_GUIDES takes at most 5 domains, got {len(value)}")
        return value

    @field_validator("PACKET_LENS")
    @classmethod
    def _cap_lens(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Lens plan section 9 caps this packet at twelve domains. Refused,
        not trimmed, like PACKET_GUIDES: which twelve to keep is the
        user's call."""
        if len(value) > PACKET_LENS_MAX:
            raise ValueError(
                f"PACKET_LENS takes at most {PACKET_LENS_MAX} domains, got {len(value)}"
            )
        return value

    @field_validator("TICK_HOURS", mode="before")
    @classmethod
    def _parse_tick_hours(cls, value):
        """Accept "10,12,14" from the environment.

        pydantic-settings expects JSON list syntax for a tuple-typed
        field read from env, so `TICK_HOURS=10,12,14` would otherwise
        fail to parse -- and the plan writes it exactly that way.
        Sorted and deduped so the heartbeat can trust the order, and
        range-checked because an hour of 25 is a typo that would
        silently disable a tick slot forever.
        """
        if isinstance(value, str):
            parts = [part.strip() for part in value.split(",") if part.strip()]
            try:
                hours = [int(part) for part in parts]
            except ValueError as exc:
                raise ValueError(
                    "TICK_HOURS must be comma-separated local hours, e.g. 10,12,14"
                ) from exc
        elif isinstance(value, (list, tuple)):
            hours = [int(part) for part in value]
        else:
            return value
        for hour in hours:
            if not 0 <= hour <= 23:
                raise ValueError(f"TICK_HOURS entries must be 0-23, got {hour}")
        return tuple(sorted(set(hours)))

    # --- 6a: idle framework (Phase 6 plan section 2; milestone 6a) ---
    # The global kill switch, same shape as OUTBOUND_ENABLED: false stops
    # planning at the first gate row (`disabled`), with nothing else
    # touched. Idle stays under its own switch rather than OUTBOUND_
    # ENABLED's because idle never sends a message at all -- the two
    # features do not overlap.
    IDLE_ENABLED: bool = True
    # How long the user must have been silent before idle work may run.
    IDLE_AFTER_H: int = 3
    # Idle's own daily spend ceiling, separate from and inside
    # DAILY_USD_CAP -- see IDLE_RESERVE_USD below for how the two relate.
    IDLE_USD_CAP: float = 0.25
    # Always kept free for live chat: idle runs only if
    # spent_today + IDLE_JOB_USD_CAP <= DAILY_USD_CAP - IDLE_RESERVE_USD.
    # Idle can never consume the reserve, by construction of that check
    # (app/core/idle/gate.py's row 9), not by a promise here.
    IDLE_RESERVE_USD: float = 0.50
    # Per-job ceiling. A job that would cross it raises JobCapHit and
    # stops, keeping whatever it already committed.
    IDLE_JOB_USD_CAP: float = 0.05
    IDLE_MAX_JOBS_PER_DAY: int = 8
    # Local hours idle may run, "HH:MM-HH:MM", wrapping past midnight
    # exactly like QUIET_START/QUIET_END (app/core/clock.py's
    # within_window). The default admits the whole day.
    IDLE_WINDOW: str = "00:00-23:59"
    # How long a reversible, done idle_run stays undoable through /digest.
    IDLE_UNDO_DAYS: int = 7
    # How many recent persona replies the `critique` kind (6c) scores per
    # run. Read only from 6c on; 6a defines it because .env.example and
    # Settings should be complete across milestones, matching this
    # file's own convention (see the module docstring).
    CRITIQUE_SAMPLE: int = 5
    # ISO weekday (1=Monday..7=Sunday) the weekly regression canary (6c)
    # runs on, matching StandingOrder.weekday's and REVIEW_DOW's own
    # convention rather than Python's Monday=0.
    CANARY_DOW: int = 3

    @field_validator("IDLE_AFTER_H", "IDLE_MAX_JOBS_PER_DAY", "IDLE_UNDO_DAYS", "CRITIQUE_SAMPLE")
    @classmethod
    def _idle_int_settings_at_least_one(cls, value: int, info) -> int:
        if value < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {value}")
        return value

    @field_validator("IDLE_USD_CAP", "IDLE_RESERVE_USD", "IDLE_JOB_USD_CAP")
    @classmethod
    def _idle_usd_settings_positive(cls, value: float, info) -> float:
        if value < 0:
            raise ValueError(f"{info.field_name} must be >= 0, got {value}")
        return value

    @field_validator("CANARY_DOW")
    @classmethod
    def _canary_dow_in_range(cls, value: int) -> int:
        if not 1 <= value <= 7:
            raise ValueError(f"CANARY_DOW must be between 1 and 7, got {value}")
        return value

    # --- 6e: hardening (Phase 6 plan section 2; milestone 6e) -----------
    #
    # Encrypted nightly backups (§9.1). BACKUP_ENABLED is the same shape
    # as OUTBOUND_ENABLED/IDLE_ENABLED: false stops the heartbeat from
    # ever enqueueing a backup job, nothing else touched. Unlike idle,
    # the backup job itself is never gated on budget, persona state or
    # the idle window -- app/ops/backup.py's own docstring says why.
    BACKUP_ENABLED: bool = True
    BACKUP_TIME: datetime.time = datetime.time(4, 0)
    BACKUP_KEEP_DAILY: int = 14
    BACKUP_KEEP_WEEKLY: int = 8
    # Public age recipient only (age1...); the matching private key never
    # touches the server. Empty by default -- until the user generates a
    # keypair offline and sets this, app/ops/backup.py records
    # backup_log.status='failed', error_code='not_configured' every
    # night rather than crashing the heartbeat.
    BACKUP_AGE_RECIPIENT: str = ""
    BACKUP_S3_ENDPOINT: str = ""
    BACKUP_S3_BUCKET: str = ""
    # "auto" is Tigris's (Railway bucket) own convention for "the
    # endpoint decides"; a real S3-compatible provider that requires a
    # specific region can still set this explicitly.
    BACKUP_S3_REGION: str = "auto"
    BACKUP_S3_ACCESS_KEY_ID: str = ""
    BACKUP_S3_SECRET_ACCESS_KEY: str = ""
    # PATH by default. A setting rather than a hardcoded path so the
    # Dockerfile's postgresql-client-18 install can be found regardless
    # of where a given base image happens to put it, without a code
    # change -- and so a test can point it at a specific pg_dump binary
    # (e.g. /usr/lib/postgresql/18/bin/pg_dump) without touching PATH.
    BACKUP_PG_DUMP: str = "pg_dump"

    UPDATE_PAYLOAD_RETENTION_DAYS: int = 30
    JOB_RETENTION_DAYS: int = 30
    # 0 means "keep forever" -- not a threshold of zero days, an off
    # switch. app/core/retention.py's own sweep treats it that way
    # explicitly rather than the validator forbidding it, because the
    # plan's own default is 0.
    MESSAGE_RETENTION_DAYS: int = 0

    # How long the heartbeat may go stale before /readyz fails and the
    # in-process watchdog (app/worker.py) kills the process so Railway's
    # restart policy brings it back (§9.6).
    LIVENESS_STALE_MIN: int = 5

    @field_validator("BACKUP_KEEP_DAILY", "BACKUP_KEEP_WEEKLY", "LIVENESS_STALE_MIN")
    @classmethod
    def _backup_int_settings_at_least_one(cls, value: int, info) -> int:
        if value < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {value}")
        return value

    @field_validator("UPDATE_PAYLOAD_RETENTION_DAYS", "JOB_RETENTION_DAYS")
    @classmethod
    def _retention_settings_at_least_one(cls, value: int, info) -> int:
        # These two are genuinely mandatory sweeps (the plan gives them
        # no "0 = off" meaning, unlike MESSAGE_RETENTION_DAYS below), so
        # 0 is rejected the same way the notebook/orders caps reject it.
        if value < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {value}")
        return value

    @field_validator("MESSAGE_RETENTION_DAYS")
    @classmethod
    def _message_retention_non_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError(f"MESSAGE_RETENTION_DAYS must be >= 0, got {value}")
        return value

    @field_validator("IDLE_WINDOW")
    @classmethod
    def _idle_window_format(cls, value: str) -> str:
        """`HH:MM-HH:MM`, both halves real wall-clock times.

        Validated here (fail loudly at boot) and parsed again by
        app/core/idle/gate.py's `parse_window` (the pure function the
        gate actually calls) -- the same "settings shape is checked at
        boot, business logic re-derives it" split TICK_HOURS and the
        PACKET_* fields already use in this file.
        """
        import re as _re

        match = _re.match(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$", value)
        if not match:
            raise ValueError(f"IDLE_WINDOW must be HH:MM-HH:MM, got {value!r}")
        sh, sm, eh, em = (int(part) for part in match.groups())
        if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
            raise ValueError(f"IDLE_WINDOW has an out-of-range time component: {value!r}")
        return value

    @field_validator("DATABASE_URL")
    @classmethod
    def _rewrite_asyncpg_scheme(cls, value: str) -> str:
        """Railway hands us postgresql://; asyncpg needs postgresql+asyncpg://."""
        if value.startswith("postgresql://"):
            return "postgresql+asyncpg://" + value[len("postgresql://") :]
        return value

    @field_validator(*_STRIPPED_FIELDS, mode="before")
    @classmethod
    def _strip_surrounding_whitespace(cls, value):
        """Trim whitespace a dashboard or a shell added to a pasted value.

        `openssl rand -hex 32` ends in a newline, a dashboard field can
        keep a trailing space, and a Windows clipboard adds CR. None of
        those are part of the credential, but all of them travel with
        it, and the resulting failure is opaque: an API key with a
        trailing CR is rejected as unauthorized by the vendor, not as
        malformed by us.

        mode="before" so this runs ahead of the other validators on
        these fields -- notably the DATABASE_URL scheme rewrite, which
        does a prefix comparison.
        """
        return value.strip() if isinstance(value, str) else value

    @field_validator("GRAPH_PRUNE_WEEKDAY")
    @classmethod
    def _graph_prune_weekday(cls, value: int) -> int:
        if not 0 <= value <= 6:
            raise ValueError("GRAPH_PRUNE_WEEKDAY must be 0 (Monday) to 6 (Sunday)")
        return value

    @field_validator("*", mode="before")
    @classmethod
    def _strip_boolean_flags(cls, value, info):
        """Trim whitespace around every boolean flag's value.

        A dashboard field kept the space after `true` in
        LENS_GARDEN_ENABLED, pydantic refused "true " as a boolean, and
        the bot could not start -- not even far enough to run its
        migrations. A flag's meaning never lives in its whitespace.
        Keyed on the annotation rather than a list, so a flag added
        later is covered too.
        """
        if isinstance(value, str) and cls.model_fields[info.field_name].annotation is bool:
            return value.strip()
        return value


def model_choices(settings: Settings) -> tuple[ModelChoice, ...]:
    """The curated model list as ModelChoice tuples, in menu order.

    MODEL_CHOICES was already validated at boot, so this only splits the
    canonical strings; a hand-built Settings that bypassed the validator
    (model_construct) still gets the same checks here.
    """
    return tuple(parse_model_choice(entry) for entry in settings.MODEL_CHOICES)


def get_settings() -> Settings:
    """Build a fresh Settings instance from the current environment."""
    return Settings()


# The env defaults of the switchable roles (app/llm/models.py's ROLE_SETTINGS).
_ROLE_MODEL_FIELDS = (
    "LLM_MODEL",
    "LLM_MODEL_CHEAP",
    "LLM_MODEL_SAFETY",
    "LLM_MODEL_JUDGE",
    "GARDEN_MODEL",
    "INTEREST_SUGGEST_MODEL",
    "RESEARCH_MODEL",
    "DEEP_MODEL",
)

# The env fields whose roles may sit on the subscription route
# (app/llm/claude_sub.py, ALLOWED_ROLES).
_SUB_ROLE_FIELDS = ("RESEARCH_MODEL", "DEEP_MODEL", "GARDEN_MODEL", "INTEREST_SUGGEST_MODEL")

VALID_MODES = ("webhook", "polling")
# Credentials and connection details with no usable default. Every one
# of these is consumed by a constructor that rejects an empty string, so
# a missing value is a boot failure, not a degraded run.
REQUIRED_ALWAYS = ("TELEGRAM_BOT_TOKEN", "DATABASE_URL", "OPENROUTER_API_KEY")
# Only webhook mode serves HTTP: it verifies the secret on every request
# and registers PUBLIC_URL with Telegram. Polling needs neither.
REQUIRED_WEBHOOK = ("TELEGRAM_SECRET_TOKEN", "PUBLIC_URL")
# Only required when PLANNER_ENABLED -- the whole feature is off by
# default and must not block boot for a deployment that never sets it.
REQUIRED_PLANNER = (
    "PLANNER_MCP_URL",
    "PLANNER_SUPABASE_URL",
    "PLANNER_OAUTH_CLIENT_ID",
    "PLANNER_OAUTH_REDIRECT_URI",
)


VALID_VAULT_MODES = ("off", "status", "mirror", "sync")
# The same floor vaultd enforces on its side (vaultd/vaultd/boot.py).
VAULT_TOKEN_MIN_CHARS = 32
# 8e: the most note chunks of one class a prompt may ever carry. A
# constant, so a deploy cannot paste a variable that floods the prompt.
NOTES_IN_PROMPT_MAX = 5
def normalize_packet_domain(part: str) -> str:
    """One packet entry, lowercased and without its FQDN dot, or a
    ValueError saying why it is not a bare domain: a scheme, a port or a
    path, or no dot at all. The env validator above (`_parse_packet`)
    and the stored packet sites (app/core/packets.py, which adds its own
    stricter checks on top) share it, so "what a packet domain looks
    like" has one definition."""
    domain = part.strip().lower().rstrip(".")
    if "/" in domain or ":" in domain:
        raise ValueError(
            f"packet entries must be bare domains, got {part!r} -- "
            "no scheme, port or path"
        )
    if "." not in domain:
        raise ValueError(f"packet entries must be domains, got {part!r}")
    return domain


# L4: the most domains PACKET_LENS may hold (lens plan section 9).
PACKET_LENS_MAX = 12

# L1: the ceiling on LENS_CATALOG_MAX_NOTES. vaultd's graph stops at
# 2000 nodes (knowledge and lens together), so a larger limit could
# never be reached honestly.
LENS_CATALOG_MAX_NOTES_CEILING = 2000
# L2: the bounds on a round's selection. More than 12 notes or 100k
# characters is not a frame any more, it is the library; under 2000
# characters not even one ordinary note fits.
ROUND_MAX_NOTES_RANGE = (1, 12)
ROUND_MAX_CHARS_RANGE = (2000, 100000)
# L3: the garden's output cap. Under 1000 tokens ten gaps do not fit;
# over 8000 is a runaway, not a report.
GARDEN_MAX_TOKENS_RANGE = (1000, 8000)
# L6a: «применить» a day. Ten is already a busy afternoon of lens
# editing; vaultd's own cap on the route is LENS_LINK_CHANGESETS_PER_DAY
# (10), so a higher value could only end in refusals.
LENS_APPLY_PER_DAY_RANGE = (1, 10)
# L6a: «набросать» a day. vaultd's inbox takes ECHO_CHANGESETS_PER_DAY
# (20) Echo notes a day, drafts and research adoptions together: five
# drafts leave room for the rest.
LENS_DRAFT_PER_DAY_RANGE = (1, 5)
# `/interests suggest`: at most 8 suggestions per batch (more is a menu,
# not a handful of ideas), and a daily quota of 0 (manual batches off)
# to 10. Under 2000 characters of lens catalog the call has nothing to
# draw on; over 20000 is a library, not a catalog. Under 500 output
# tokens even three suggestions with their reasons do not fit; over 4000
# is a runaway.
INTEREST_SUGGEST_MAX_RANGE = (1, 8)
INTEREST_SUGGEST_PER_DAY_RANGE = (0, 10)
WEB_SEARCH_PER_DAY_RANGE = (0, 50)
WEB_AUTO_PER_DAY_RANGE = (0, 20)
WEB_AUTO_DETECT_PER_DAY_RANGE = (0, 200)
INTEREST_SUGGEST_MAX_CHARS_RANGE = (2000, 20000)
INTEREST_SUGGEST_MAX_TOKENS_RANGE = (500, 4000)
# A distill's output cap: under 1000 tokens six cards do not fit; over
# 8000 is a runaway, not six cards.
RESEARCH_DISTILL_MAX_TOKENS_RANGE = (1000, 8000)
_VAULT_PRIVATE_SUFFIX = ".railway.internal"
_VAULT_LOCAL_HOSTS = ("127.0.0.1", "localhost")
_HOSTNAME_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)*$")


def vault_url_problem(url: str) -> str | None:
    """Why VAULT_URL is unacceptable, or None. Never includes the value.

    Strict on purpose (phase-8 plan section 3): scheme `http`, a host on
    Railway's private network (or exactly 127.0.0.1/localhost for local
    dev), no userinfo, no path, no query. The bearer token rides on
    every request to this URL, so anything that could point it at the
    public internet -- a typo'd suffix, `https://` to a public proxy, an
    `@` that moves the real host after it -- is refused rather than
    guessed at.
    """
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return "is empty or contains whitespace"
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return "does not parse as a URL"
    if parts.scheme != "http":
        return "must use http:// (traffic on the private network is already encrypted)"
    if "@" in parts.netloc:
        return "must not carry a username or password"
    if parts.path not in ("", "/") or parts.query or parts.fragment or "?" in url or "#" in url:
        return "must have no path, query or fragment"
    host = (parts.hostname or "").lower()
    if not _HOSTNAME_RE.match(host):
        return "has an invalid host"
    private = host.endswith(_VAULT_PRIVATE_SUFFIX) and len(host) > len(_VAULT_PRIVATE_SUFFIX)
    if not (private or host in _VAULT_LOCAL_HOSTS):
        return "must point at a *.railway.internal host (or 127.0.0.1/localhost locally)"
    if port is not None and not 0 < port < 65536:
        return "has an invalid port"
    return None


def missing_required(settings: Settings) -> list[str]:
    """Names of settings that must be set before the app can run.

    Names only, never values -- this list is printed and logged.
    """
    missing = [name for name in REQUIRED_ALWAYS if not getattr(settings, name)]
    # 0 is the field default, and chat ids are never 0, so it reads as unset.
    if settings.ALLOWED_CHAT_ID == 0:
        missing.append("ALLOWED_CHAT_ID")
    if settings.MODE == "webhook":
        missing.extend(name for name in REQUIRED_WEBHOOK if not getattr(settings, name))
    if settings.PLANNER_ENABLED:
        missing.extend(name for name in REQUIRED_PLANNER if not getattr(settings, name))
    return missing


def check_runtime_settings(settings: Settings) -> None:
    """Exit with a message naming what is missing, before anything is built.

    Deliberately NOT a pydantic validator: Settings() is constructed all
    over the test suite with a handful of relevant fields, and a
    validator would make every one of those raise.

    It exists because the constructors that actually fail do so with
    errors that point somewhere else. An unset OPENROUTER_API_KEY
    surfaces as the openai SDK's "Missing credentials ... set the
    OPENAI_API_KEY environment variable" -- a variable this app does not
    read, naming a vendor it does not call -- and an unset
    TELEGRAM_BOT_TOKEN as aiogram's bare "Token is invalid!". Both
    arrive as a traceback from inside a dependency, after the process
    has already died and taken the healthcheck with it.

    Every missing name is reported at once, so a misconfigured deploy
    takes one round trip to fix rather than one per variable.
    """
    if settings.MODE not in VALID_MODES:
        raise SystemExit(
            f"MODE must be one of {', '.join(VALID_MODES)}, got {settings.MODE!r}. "
            "Anything else silently starts the polling transport, which serves no "
            "HTTP and so can never answer a platform healthcheck."
        )

    missing = missing_required(settings)
    if missing:
        raise SystemExit(
            "Missing required environment variables: "
            + ", ".join(missing)
            + ". Set them in the deployment environment (or .env locally); "
            "see .env.example for the full list."
        )

    # Checked here rather than as a validator on the field, because a
    # pydantic ValidationError renders the offending input_value into
    # the message -- which put a live webhook secret into the platform's
    # deploy logs, where anyone with read access to the project can see
    # it. Nothing that validates a credential may echo it.
    token = settings.TELEGRAM_SECRET_TOKEN
    if token and not _SECRET_TOKEN_RE.match(token):
        raise SystemExit(
            "TELEGRAM_SECRET_TOKEN must match Telegram's charset "
            "^[A-Za-z0-9_-]{1,256}$ (the value is deliberately not shown). "
            "Surrounding whitespace is stripped automatically, so this means "
            "the value itself contains a character outside that set -- most "
            "often a line break from a multi-line paste."
        )

    # Web-chat plan track 2 (design section 9). Three checks, all fatal,
    # all reported without ever printing WEB_PASSPHRASE_HASH: a web UI
    # exposed to the public internet with no passphrase, over plaintext
    # HTTP, or attached to a transport that serves no HTTP at all, is a
    # deploy mistake worth dying loudly over rather than starting dark.
    if settings.WEB_UI_ENABLED:
        if settings.MODE != "webhook":
            raise SystemExit(
                "WEB_UI_ENABLED requires MODE=webhook. Polling mode serves no "
                "HTTP (app/main.py's _run_polling_mode never builds a web.Application), "
                "so there is nothing for the web chat to attach to."
            )
        if not _web_ui_origin_is_permitted(settings.PUBLIC_URL):
            raise SystemExit(
                "WEB_UI_ENABLED requires PUBLIC_URL to be an https:// URL "
                "(http://localhost or http://127.0.0.1 is allowed for local "
                "development only). The web login cookie is Secure and the "
                "CSRF Origin check compares against this URL's origin, so an "
                "http:// deploy target is refused rather than silently serving "
                "the login page over plaintext."
            )
        if not _PASSPHRASE_HASH_RE.match(settings.WEB_PASSPHRASE_HASH):
            raise SystemExit(
                "WEB_PASSPHRASE_HASH is missing or malformed (the value is "
                "deliberately not shown). Generate one with "
                "`uv run python scripts/web_passphrase.py` and set it in the "
                "deployment environment; the expected shape is "
                "scrypt$17$8$1$<salt>$<hash>."
            )

    if settings.MINIAPP_ENABLED and not settings.WEB_UI_ENABLED:
        raise SystemExit(
            "MINIAPP_ENABLED requires WEB_UI_ENABLED: the Mini App is served by "
            "the web UI's server and talks to its /api."
        )
    if not 60 <= settings.MINIAPP_AUTH_MAX_AGE_S <= 86400:
        raise SystemExit("MINIAPP_AUTH_MAX_AGE_S must be between 60 and 86400.")

    # An env default on the Anthropic route must be a model the route
    # serves, with the key that connects it: otherwise every call of
    # that role fails, from the first turn on.
    from app.llm import anthropic_api

    for name in _ROLE_MODEL_FIELDS:
        value = getattr(settings, name)
        if not anthropic_api.is_anthropic(value):
            continue
        if anthropic_api.known(value) is None:
            raise SystemExit(
                f"{name}: only {', '.join(anthropic_api.MODELS)} are served by the "
                "Anthropic route."
            )
        if not settings.ANTHROPIC_API_KEY:
            raise SystemExit(f"{name} names an Anthropic route model; set ANTHROPIC_API_KEY.")

    # The same for the subscription route, plus its narrower rule: only
    # roles whose work can wait may sit on it (app/llm/claude_sub.py, ALLOWED_ROLES).
    from app.llm import claude_sub

    if not 10 <= settings.CLAUDE_SUB_TIMEOUT_S <= 600:
        raise SystemExit("CLAUDE_SUB_TIMEOUT_S must be between 10 and 600.")
    if not 1 <= settings.CLAUDE_SUB_SEARCH_TURNS <= 10:
        raise SystemExit("CLAUDE_SUB_SEARCH_TURNS must be between 1 and 10.")
    if not 1 <= settings.CLAUDE_SUB_SKIP_PERCENT <= 100:
        raise SystemExit("CLAUDE_SUB_SKIP_PERCENT must be between 1 and 100.")
    if not 1 <= settings.CLAUDE_SUB_MAX_CALLS_PER_DAY <= 1000:
        raise SystemExit("CLAUDE_SUB_MAX_CALLS_PER_DAY must be between 1 and 1000.")
    if settings.CLAUDE_SUB_ENABLED and not settings.CLAUDE_CODE_OAUTH_TOKEN:
        raise SystemExit(
            "CLAUDE_SUB_ENABLED requires CLAUDE_CODE_OAUTH_TOKEN (`claude setup-token`)."
        )
    for name in _ROLE_MODEL_FIELDS:
        value = getattr(settings, name)
        if not claude_sub.is_claude_sub(value):
            continue
        if claude_sub.known(value) is None:
            raise SystemExit(
                f"{name}: only {', '.join(claude_sub.MODELS)} are served by the "
                "subscription route."
            )
        if name not in _SUB_ROLE_FIELDS:
            raise SystemExit(
                f"{name} cannot name a subscription model: only "
                f"{', '.join(_SUB_ROLE_FIELDS)} may (work that can wait only)."
            )
        if not settings.CLAUDE_SUB_ENABLED:
            raise SystemExit(
                f"{name} names a subscription model; set CLAUDE_SUB_ENABLED=true "
                "and CLAUDE_CODE_OAUTH_TOKEN."
            )

    if settings.CLAUDE_ACCESS_ENABLED and (
        settings.MODE != "webhook" or not settings.PUBLIC_URL.strip().startswith("https://")
    ):
        raise SystemExit(
            "CLAUDE_ACCESS_ENABLED requires MODE=webhook and an https:// PUBLIC_URL: "
            "claude.ai reaches the connector only over public HTTPS, and the "
            "authorization server's cookie is Secure."
        )
    if not 1 <= settings.CLAUDE_WINDOW_MAX_HOURS <= 24:
        raise SystemExit("CLAUDE_WINDOW_MAX_HOURS must be between 1 and 24.")

    check_code_access_settings(settings)
    check_vault_settings(settings)


# CW1: the bounds on CODE_FILES_PER_WINDOW (plan section 4.1).
CODE_FILES_PER_WINDOW_RANGE = (1, 20000)
_CODE_TOKEN_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def check_code_access_settings(settings: Settings) -> None:
    """The code window's part of the boot check (anchor-code-window-plan.md
    section 4.1). The hash is never echoed: it is not the token, but it
    confirms a guess at it."""
    low, high = CODE_FILES_PER_WINDOW_RANGE
    if not low <= settings.CODE_FILES_PER_WINDOW <= high:
        raise SystemExit(
            f"CODE_FILES_PER_WINDOW must be between {low} and {high}, "
            f"got {settings.CODE_FILES_PER_WINDOW}."
        )
    if not settings.CODE_ACCESS_ENABLED:
        return
    if settings.MODE != "webhook" or not settings.PUBLIC_URL.strip().startswith("https://"):
        raise SystemExit(
            "CODE_ACCESS_ENABLED requires MODE=webhook and an https:// PUBLIC_URL: "
            "Claude Code reaches the code window only over public HTTPS."
        )
    if settings.VAULT_MODE == "off":
        raise SystemExit(
            "CODE_ACCESS_ENABLED requires VAULT_MODE other than off: the code window "
            "relays notes from the vault service."
        )
    if not _CODE_TOKEN_SHA256_RE.match(settings.CODE_ACCESS_TOKEN_SHA256):
        raise SystemExit(
            "CODE_ACCESS_TOKEN_SHA256 must be the 64-character hex sha256 of the code "
            "window's token (the value is deliberately not shown)."
        )


def _web_ui_origin_is_permitted(public_url: str) -> bool:
    """https://, or http://localhost[:port] / http://127.0.0.1[:port] for dev.

    Parsed with urllib.parse rather than a string prefix check: a naive
    `.startswith("http://localhost")` would also accept
    "http://localhost.evil.example", which is not the same host at all.
    """
    parsed = urllib.parse.urlparse(public_url.strip())
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")


def check_vault_settings(settings: Settings) -> None:
    """The vault's part of the boot check (phase-8 plan section 3).

    The mode is echoed (it is not a secret); the token and the URL
    never are. The token and URL are checked whenever the mode is not
    `off` *or* a token is set, because from 8b on a set token alone
    makes /delete reach the vault service, in any mode.
    """
    for name in ("VAULT_KNOWLEDGE_IN_PROMPT", "VAULT_PERSONAL_IN_PROMPT"):
        value = getattr(settings, name)
        if not 0 <= value <= NOTES_IN_PROMPT_MAX:
            raise SystemExit(f"{name} must be between 0 and {NOTES_IN_PROMPT_MAX}, got {value}.")
    if not 1 <= settings.LENS_CATALOG_MAX_NOTES <= LENS_CATALOG_MAX_NOTES_CEILING:
        raise SystemExit(
            f"LENS_CATALOG_MAX_NOTES must be between 1 and {LENS_CATALOG_MAX_NOTES_CEILING}, "
            f"got {settings.LENS_CATALOG_MAX_NOTES}."
        )
    for name, (low, high) in (
        ("LENS_ROUND_MAX_NOTES", ROUND_MAX_NOTES_RANGE),
        ("LENS_ROUND_MAX_CHARS", ROUND_MAX_CHARS_RANGE),
        ("GARDEN_MAX_TOKENS", GARDEN_MAX_TOKENS_RANGE),
        ("LENS_APPLY_PER_DAY", LENS_APPLY_PER_DAY_RANGE),
        ("LENS_DRAFT_PER_DAY", LENS_DRAFT_PER_DAY_RANGE),
        ("RESEARCH_DISTILL_MAX_TOKENS", RESEARCH_DISTILL_MAX_TOKENS_RANGE),
        ("INTEREST_SUGGEST_PER_DAY", INTEREST_SUGGEST_PER_DAY_RANGE),
        ("WEB_SEARCH_PER_DAY", WEB_SEARCH_PER_DAY_RANGE),
        ("WEB_AUTO_PER_DAY", WEB_AUTO_PER_DAY_RANGE),
        ("WEB_AUTO_DETECT_PER_DAY", WEB_AUTO_DETECT_PER_DAY_RANGE),
        ("INTEREST_SUGGEST_MAX", INTEREST_SUGGEST_MAX_RANGE),
        ("INTEREST_SUGGEST_MAX_CHARS", INTEREST_SUGGEST_MAX_CHARS_RANGE),
        ("INTEREST_SUGGEST_MAX_TOKENS", INTEREST_SUGGEST_MAX_TOKENS_RANGE),
    ):
        value = getattr(settings, name)
        if not low <= value <= high:
            raise SystemExit(f"{name} must be between {low} and {high}, got {value}.")
    mode = settings.VAULT_MODE
    if mode not in VALID_VAULT_MODES:
        raise SystemExit(
            f"VAULT_MODE must be one of {', '.join(VALID_VAULT_MODES)}, got {mode!r}."
        )
    token = settings.VAULT_API_TOKEN
    if mode == "off" and not token:
        return
    if len(token) < VAULT_TOKEN_MIN_CHARS:
        raise SystemExit(
            f"VAULT_API_TOKEN must be at least {VAULT_TOKEN_MIN_CHARS} characters when "
            "VAULT_MODE is not off (the value is deliberately not shown). Use the same "
            "value as on the vault service."
        )
    problem = vault_url_problem(settings.VAULT_URL)
    if problem is not None:
        raise SystemExit(f"VAULT_URL {problem} (the value is deliberately not shown).")
    if not 1 <= settings.VAULT_MAX_WRITES_PER_PASS <= 1000:
        raise SystemExit(
            "VAULT_MAX_WRITES_PER_PASS must be between 1 and 1000, got "
            f"{settings.VAULT_MAX_WRITES_PER_PASS}."
        )
