"""The lens garden's Telegram message and its `lg:` buttons (L3 spec
section 2, anchor-lens-plan.md section 8).

The idle job (app/core/idle/lens_garden.py) records a run and sends
nothing: idle never reaches Telegram. Delivery rides the vault pass
instead. app/worker.py's `_send_garden_cards`, a sibling of the pass's
own update hook with its own try/except, calls `send_pending` after
every VAULT_SYNC pass, so the run's report note has been written by the
time the message can name it, and an unsent run is retried every
minute. It cannot live in app/tg/vault.py: app/tg/lens.py imports that
module, which would make an import cycle once /lens reads the garden.

**One message per run** (the owner's amendment (b) to the L3 spec,
which had one card per gap, up to ~15 at once): a header -- the week,
the counts of new, reopened and older open gaps, and the report's path
once written -- then the gaps, numbered, each with its kind, titles,
proposed title, detail and «снова» when a later run found a gap marked
done still undone. The keyboard has a row per open gap, «N · сделал»
(`lg:d:<gap id>:<epoch>`) and «N · не нужно» (`lg:n:<gap id>:<epoch>`).
A tap updates that gap, answers the callback and edits the *same*
message: the item gains «— отмечено: …», its row goes, and the keyboard
goes with the last row. The run keeps the gaps it was sent with, in
order (app/vault/lens.py's `run_message_state`), so the numbering holds
on every re-render, even after a later run has reopened one of them
into its own message.

**Sent only while** `LENS_GARDEN_ENABLED` is on, `may_report_now`
allows it (a pause, /quiet, quiet hours: the garden may finish at
night), and `WELFARE_COOLDOWN_H` has passed since `welfare_at` -- the
same hold app/core/outbound_gate.py gives WEEKLY_REVIEW. It is an
out-of-character report like a /read completion line: no Outbound row,
no counters. A hold sends nothing and loses nothing; the run stays
unsent until a pass finds the way clear. A 429 (or any send failure)
propagates to the hook and the next minute's pass tries again. The run
is marked sent after the send: a crash between the two sends the
message twice, and the first copy's buttons are then stale, because
each gap stores the id of the message that carries it.

Telegram's 4096 characters: details, then titles, are shortened until
the message fits (`render`); the report note has them whole.

The epoch in every button is there for the reason it is in `v:`: /delete
restarts identities, so a button from before it must never decide a
gap of the new garden. A press that does not match
`^lg:(d|n|r|a|x|k|p|s|w|q):[0-9]+:[a-z2-7]{6}$` exactly (at most 22 bytes)
is stale.

**L4: lens research** (anchor-lens-plan.md section 9, the L4 spec
section 1 with the owner's amendments). Below a live gap's row, a
`missing_note`, `tension` or `bridge` gap gets its own row «N ·
исследовать» (`lg:r:`) while the gap was never researched (it has no
lens job: `research_requested_at` and the job are committed together,
and study jobs are never deleted short of /delete) and research can
run at all (`research_on`: RESEARCH_ENABLED, LENS_ENABLED,
LENS_GARDEN_ENABLED and IDLE_ENABLED, and a non-empty PACKET_LENS). The
tap is one transaction: `lens.request_research` (open -> researched,
once per gap), then `jobs.enqueue_lens_study` (/study's checks and
quota, no queue row, so /study's completion message can never fire);
a refusal rolls both back and the gap stays open. The item then reads
«— исследую, итог придёт отдельным сообщением».

**The result is its own message, as soon as the job finishes** (the
owner's amendment (b), replacing the spec's delivery in the next garden
message). `send_research_results`, called by the same worker hook as
`send_pending` under the same holds, sends one message per finished
lens job: the gap line, up to `RESULT_MAX_CARDS` «• card text
(domain · kind; подтверждает other-domain)» lines (the source's tier
and the cross-check's verdict, when there is one), «скрыто: H» for
hidden cards, and «в Inbox»
(`lg:a:`) / «не нужно» (`lg:x:`). A tap edits that same message with
its outcome and removes the keyboard: «в Inbox» goes through
app/core/echo_write.py (one knowledge note in vaultd's inbox, the gap
to done), «не нужно» rejects the cards and sends the gap back to open.
A job that found nothing or had every card hidden sends a short
«ничего не нашлось» message instead (one that failed, «не получилось»
and why), and the gap goes back to open --
with `research_requested_at` kept, so it is never researched twice.
Either way the garden message is re-rendered, so the gap's own row
reads the truth. `offered_at` on the job and the result message's id
on the gap track the send; a job whose gap has gone (or was resolved
meanwhile) is marked offered with nothing sent.

**L6a: «применить»** (docs/decisions.md, L6a). A live `link` gap gets a
row «N · применить» (`lg:p:`) while app/core/lens_assist.py's `apply_on`
holds (LENS_APPLY_ENABLED on top of the garden's switches) and no draft
of it is queued, ready or being written. The tap writes nothing to the
vault: it queues a job that asks the garden's model for one line on why
the two notes connect (the daily quota LENS_APPLY_PER_DAY, the budget,
and vaultd's own VAULT_LENS_LINKS are checked first), and the item reads
«— пишу строку связи…». `send_assist_results`, called after the job and
after every vault pass under the same holds, sends the line as its own
card: how the sentence will read in each note (at the end of its text,
or under «Мостики» when the two notes' domains differ: vaultd places it
by the vault's link grammar), «Точно?», and «Да, записать» (`lg:w:`) /
«Нет» (`lg:q:`). Only «Да, записать» writes,
through app/core/echo_write.py's `write_gap_draft` (vaultd's `POST
/v1/echo/links`, compare-and-swap on the versions Echo read, one Echo
changeset for both notes, `/lens undo` takes it back); the gap moves to
done and the next garden rechecks it. A failed line says why, with the
code when there is no plain phrase for it.

**L6a: «проверить» and «набросать».** Under every live gap, and under a
done gap this message carries, «N · проверить» (`lg:k:`) rechecks the
gap now, in code (app/core/lens_assist.py's `check_gap`: the weekly
garden's recheck on the lens graph as the last vault pass left it; no
model, no spend, nothing written to the vault): done and closed, gone,
still open, reopened in place (a done gap that is still not done), or
not visible yet (a done gap marked under ten minutes ago: the edit may
not have reached Echo). A live `missing_note` gap gets «N · набросать»
(`lg:s:`) beside it while `draft_on` holds (LENS_DRAFT_ENABLED) and no
draft of it is live: the same model drafts a short knowledge note on
the missing title from the lens notes that mention it (the daily quota
LENS_DRAFT_PER_DAY), and its preview comes as its own card with «в
Inbox» (`lg:w:`) / «не нужно» (`lg:q:`); only «в Inbox» writes, through
`write_gap_draft` (vaultd's inbox, one Echo changeset, `/lens undo`).

Telegram only: the router's is_web_sink guard and app/web/ingress.py's
BLOCKED_CALLBACK_PREFIX both refuse `lg:`; the message is never sent to
the web chat.

Logs carry run, job and gap ids, counts and outcomes, never a title,
detail, card text, quote, URL, domain or path (app/log.py), and never a
message id. A research line (L4) never carries a gap id: with it, the
logs would tell a researched gap from a resolved one, which
`lens.gaps()` shows alike as `closed` (the L4 spec section 6). This module reaches the garden only through
app/vault/lens.py (tests/test_vault_notes_isolation.py).
"""

from __future__ import annotations

import datetime
import logging
import re
from collections.abc import Callable, Mapping

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import Settings
from app.core import echo_note, echo_write, lens_assist
from app.core.clock import Clock
from app.core.report import may_report_now
from app.core.state import get_state
from app.research import jobs
from app.tg import research as research_ui
from app.tg.research import DISABLED as RESEARCH_DISABLED
from app.tg.research import STUDY_REFUSALS
from app.tg.send import MESSAGE_LIMIT, answer_callback, edit_keyboard, send_keyboard
from app.vault import lens
from app.vault.client import VaultClient

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "lg:"
# The callback grammar: `lg:d:` done, `lg:n:` not needed (L3), `lg:r:`
# research, and on a research's result message `lg:a:` into the inbox
# and `lg:x:` not needed (L4); `lg:k:` «проверить», `lg:p:` «применить»,
# `lg:s:` «набросать», and on a draft's card `lg:w:` «Да, записать» / «в
# Inbox» and `lg:q:` «Нет» / «не нужно» (L6a). ASCII digits only (`\d` would take any
# Unicode digit) and matched whole, with fullmatch (`$` would allow a
# trailing newline). The longest, `lg:r:2147483647:abcdef`, is 22 bytes,
# well inside Telegram's 64.
CALLBACK_RE = re.compile(r"lg:(d|n|r|a|x|k|p|s|w|q):([0-9]+):([a-z2-7]{6})")
DONE = "done"
DISMISSED = "dismissed"
RESEARCH = "research"
ADOPT = "adopt"
DECLINE = "decline"
CHECK = "check"
APPLY = "apply"
DRAFT = "draft"
WRITE = "write"
DISCARD = "discard"
_ACTIONS = {
    "d": DONE, "n": DISMISSED, "r": RESEARCH, "a": ADOPT, "x": DECLINE,
    "k": CHECK, "p": APPLY, "s": DRAFT, "w": WRITE, "q": DISCARD,
}
# A gap's id is a Postgres integer; a larger one is simply not a gap.
_MAX_ID = 2**31 - 1

HEADER_LINE = "Сад линзы, неделя {week}."
COUNTS_LINE = "Новых: {new} · снова: {reopened} · открыто с прошлых недель: {older}"
REPORT_LINE = "Заметка: {path}"
SHORTENED_LINE = "Текст сокращён, полностью — в заметке."
SHORTENED_NO_REPORT_LINE = "Текст сокращён."

KIND_LABELS = {
    "link": "Связь",
    "missing_note": "Нет заметки",
    "tension": "Противоречие",
    "bridge": "Мост",
}
AGAIN_MARK = " (снова)"
MENTIONED_BY = " — упоминают {titles}"
MARK_DONE = "— отмечено: сделал (проверь кнопкой или в следующем саду)"
MARK_DISMISSED = "— отмечено: не нужно"
MARK_CLOSED = "— закрыто"
MARK_MOVED = "— перенесено в новое сообщение сада"
# L4: a gap's research, as its garden item shows it.
MARK_RESEARCHING = "— исследую, итог придёт отдельным сообщением"
MARK_RESEARCHED = "— исследовано, итог — в отдельном сообщении"
MARK_ADOPTED = "— записано в Inbox (проверю в следующем саду)"
MARK_RESEARCH_SPENT = "— исследовано, в Inbox ничего не записано"
# L6a: «применить» on a link gap and «набросать» on a missing note, as
# the garden item shows them.
MARK_APPLYING = "— пишу строку связи…"
MARK_APPLY_READY = "— строка готова, подтверждение — отдельным сообщением"
MARK_APPLIED = "— строка дописана в обе заметки (проверю)"
MARK_DRAFTING = "— набрасываю заметку…"
MARK_DRAFT_READY = "— набросок готов, отдельным сообщением"
MARK_DRAFTED = "— набросок записан в Inbox (проверю)"

DONE_BUTTON = "{n} · сделал"
DISMISS_BUTTON = "{n} · не нужно"
RESEARCH_BUTTON = "{n} · исследовать"
CHECK_BUTTON = "{n} · проверить"
APPLY_BUTTON = "{n} · применить"
DRAFT_BUTTON = "{n} · набросать"

DONE_ANSWER = "Отмечено: сделал."
DISMISSED_ANSWER = "Отмечено: не нужно."
RESEARCH_ANSWER = "Исследую."
STALE_ANSWER = "Устарело"
# L6a: «проверить», by lens_assist.check_gap's outcome (a stale tap
# answers STALE_ANSWER).
CHECK_ANSWERS = {
    "resolved": "Проверил: сделано — пункт закрыт.",
    "gone": "Проверил: заметок пункта больше нет в линзе — закрыт.",
    "reopened": "Проверил: ещё не сделано — пункт снова открыт.",
    "still_open": "Проверил: пока не сделано.",
    "pending": "Пока не вижу: правка могла ещё не дойти до Echo — проверь через пару минут.",
    "researching": "Пока исследую — проверю после.",
}
# A tap whose gap's notes are not in the lens now, by id or by the title
# the gap stored (app/vault/lens.py's `create_draft`): what to do next.
# A note can be away for one vault pass and back in the next (or not
# hashed yet), and «Проверить» closes a gap whose notes are gone for
# good, so the answer says to wait first. Telegram and the Mini App both
# answer with it.
GONE_REFUSAL = (
    "Не вижу заметок этого пункта в линзе: их убрали, переименовали "
    "или хранилище ещё не синхронизировалось. Попробуй позже. "
    "Если они ушли насовсем, «Проверить» закроет пункт."
)
# A tap whose note's stored title is now more than one note's
# (`create_draft`'s `ambiguous`): not guessed. Renaming one of them
# makes the gap's note the only one again.
AMBIGUOUS_REFUSAL = (
    "В линзе теперь несколько заметок с названием из этого пункта — "
    "не угадываю, какая нужна. Переименуй лишнюю и попробуй снова."
)
# L6a: «применить» / «набросать», and why not.
APPLY_ANSWER = "Пишу строку связи — пришлю отдельным сообщением."
DRAFT_ANSWER = "Набрасываю заметку — пришлю отдельным сообщением."
APPLY_REFUSALS = {
    lens_assist.OFF: "Это выключено.",
    lens_assist.VAULT_OFF: "В хранилище это выключено (VAULT_LENS_LINKS).",
    lens_assist.QUOTA: "На сегодня всё: {n} в день.",
    lens_assist.CAP: STUDY_REFUSALS.get("cap", RESEARCH_DISABLED),
    "busy": "Уже пишу — дождись сообщения.",
    "unlinkable": "Эту связь не дописать автоматически: название заметки нельзя сделать ссылкой.",
    "gone": GONE_REFUSAL,
    lens_assist.AMBIGUOUS: AMBIGUOUS_REFUSAL,
}
# «Набросать»'s own words where they differ (none, for now).
DRAFT_REFUSALS = {**APPLY_REFUSALS}

# L4, the owner's amendment (b): a finished research's own message.
RESULT_HEADER = "Сад линзы: исследование."
RESULT_CARD_LINE = "• {text} ({source})"
# Inside the parentheses: the source's kind (app/research/sources.py),
# then what another publisher's page said (app/research/crosscheck.py).
RESULT_TIER = " · {tier}"
RESULT_CORROBORATION = {
    "supported": "; подтверждает {domain}",
    "contradicted": "; противоречит {domain}",
}
RESULT_MORE_LINE = "Ещё карточек: {n} — войдут в заметку."
RESULT_HIDDEN_LINE = "скрыто: {n}"
RESULT_NOTHING_LINE = "Ничего не нашлось. Пункт снова открыт в сообщении сада."
# A research that failed says why, in research's words (app/tg/
# research.py's error_phrase: the fallback carries the code).
RESULT_FAILED_LINE = "Не получилось: {error}. Пункт снова открыт в сообщении сада."
RESULT_MAX_CARDS = 6
ADOPT_BUTTON = "в Inbox"
DECLINE_BUTTON = "не нужно"
# What a tap on the result message appends to it (and the keyboard goes).
RESULT_ADOPTED = "— записано в Inbox. Отменить: /lens undo"
RESULT_DECLINED = "— не нужно"
RESULT_EMPTY = "— карточек не осталось"
_RESULT_OUTCOMES = (RESULT_ADOPTED, RESULT_DECLINED, RESULT_EMPTY)
ADOPTED_ANSWER = "Записано в Inbox."
EMPTY_ANSWER = "Карточек не осталось."
REFUSED_ANSWER = "Не получилось записать в Inbox."
UNAVAILABLE_ANSWER = "Хранилище не ответило. Попробуй ещё раз."

# L6a: the link card «применить» leads to, and its two buttons.
LINK_HEADER = "Сад линзы: связь."
LINK_INTRO = (
    "Допишу в обе заметки фразу со ссылкой — в конец текста, "
    "а если у заметок разные domain, в раздел «Мостики»:"
)
LINK_ITEM = "[[{other}]] — {line} (в «{note}»)"
LINK_CONFIRM = "Точно?"
LINK_FAILED_LINE = "Не получилось написать строку: {error}. Пункт открыт — можно нажать «применить» ещё раз."
WRITE_BUTTON = "Да, записать"
DISCARD_BUTTON = "Нет"
# What a tap on the link card appends to it (and the keyboard goes).
LINK_WRITTEN = "— дописано в обе заметки. Отменить: /lens undo"
LINK_DECLINED = "— не нужно"
LINK_CHANGED = "— заметку меняли после чтения; нажми «применить» снова"
LINK_EXISTS = "— связь уже есть"
LINK_REFUSED = "— хранилище отказало; ничего не записано"
# vaultd's rule refusal `bridges_full` (anchor-vault-org-plan.md section
# 1.4): no path, no note content, just the rule and what to do.
LINK_BRIDGES_FULL = (
    "— в «Мостиках» одной из заметок уже две ссылки; ничего не записано. "
    "Освободи место — и нажми «применить» снова"
)
BRIDGES_FULL_ANSWER = "В «Мостиках» уже две ссылки."
WRITTEN_ANSWER = "Дописано."
EXISTS_ANSWER = "Связь уже есть."
CHANGED_ANSWER = "Заметку меняли после чтения."
LINK_REFUSED_ANSWER = "Хранилище отказало."
# A confirm while its kind is switched off: nothing written, the card kept.
OFF_ANSWER = "Сейчас это выключено — ничего не записано."
# L6a: the drafted note's card «набросать» leads to.
DRAFT_HEADER = "Сад линзы: набросок."
DRAFT_WRITE_LINE = "Запишу в Inbox как «{name}». Отменить потом: /lens undo"
DRAFT_FAILED_LINE = "Не получилось набросать заметку: {error}. Пункт открыт — можно нажать «набросать» ещё раз."
DRAFT_CHANGED = "— заметки линзы меняли после чтения; нажми «набросать» снова"
_LINK_CARD_OUTCOMES = (
    LINK_WRITTEN, LINK_DECLINED, LINK_CHANGED, LINK_EXISTS, LINK_REFUSED, LINK_BRIDGES_FULL,
    DRAFT_CHANGED,
)
# Why a line was not made (`lens_gap_draft.error_code`), in plain words;
# any other code reads as research's error phrase, which carries the
# code itself, so a report of it can be matched with the logs.
ASSIST_ERRORS = {
    lens_assist.SCREENED: "ответ модели не прошёл проверку",
    lens_assist.EMPTY: "модель вернула пустой ответ",
    lens_assist.PARSE_FAIL: "модель ответила не по формату",
    lens_assist.CAP: "дневной бюджет исчерпан",
    lens_assist.OFF: "это выключили",
    lens_assist.GONE: "одной из заметок уже нет в линзе",
    lens_assist.SUB_BUSY: "подписка Claude на лимите — попробуй позже",
    "interrupted": "задача не завершилась",
}

ELLIPSIS = "…"
# Tried in order until the message fits: (detail cap, title cap), None
# meaning whole and 0 leaving the detail out.
_SHORTENING = ((None, None), (200, None), (120, None), (60, 60), (0, 40), (0, 20))
# The result message's steps: (card text cap, title cap).
_RESULT_SHORTENING = ((300, None), (160, 60), (80, 40))

# Telegram's cap on one inline keyboard's buttons.
KEYBOARD_MAX_BUTTONS = 100

HELD_OFF = "off"
HELD_QUIET = "quiet"
HELD_WELFARE = "welfare"


# --- the message -----------------------------------------------------------------


def _one_line(value: str) -> str:
    """Model and title text on one line: a detail with a line break could
    otherwise pass for another numbered item."""
    return " ".join((value or "").split())


def _cap(value: str, limit: int | None) -> str:
    value = _one_line(value)
    if limit is None or len(value) <= limit:
        return value
    return value[: max(limit - 1, 0)].rstrip() + ELLIPSIS


def _quoted(titles, title_cap: int | None) -> str:
    return ", ".join(f"«{_cap(t, title_cap)}»" for t in titles)


def _gap_line(kind: str, titles, title: str | None, title_cap: int | None) -> str:
    """A gap's kind and notes: «Нет заметки: «X» — упоминают «A»» for a
    missing note, «Мост: «A» — «B»» for the rest. The garden item and
    the result message share it."""
    label = KIND_LABELS.get(kind, kind)
    if kind == "missing_note" and title:
        line = f"{label}: «{_cap(title, title_cap)}»"
        if titles:
            line += MENTIONED_BY.format(titles=_quoted(titles, title_cap))
        return line
    return f"{label}: " + " — ".join(f"«{_cap(t, title_cap)}»" for t in titles)


def research_on(settings: Settings) -> bool:
    """Whether «исследовать» may be offered at all (the L4 spec section 1):
    every switch lens research needs (`jobs.lens_research_enabled`), and
    a packet to search. A dead button is worse than none."""
    return jobs.lens_research_enabled(settings) and bool(settings.PACKET_LENS)


def _live(message: lens.GardenMessage, gap: lens.MessageGap) -> bool:
    """Whether this gap has its row on this message's keyboard: every
    open gap before the message is sent, and afterwards the ones
    app/vault/lens.py still calls actionable (open, and carried by this
    message rather than a later run's)."""
    if message.tg_message_id is None:
        return gap.status == "open"
    return gap.actionable


def _checkable(message: lens.GardenMessage, gap: lens.MessageGap) -> bool:
    """Whether this gap's «проверить» is on this message (L6a): every
    open gap before the message is sent, and afterwards an open or done
    gap this message still carries."""
    if message.tg_message_id is None:
        return gap.status == "open"
    return gap.checkable


def _mark(
    message: lens.GardenMessage,
    gap: lens.MessageGap,
    research: Mapping[int, str],
    assist: Mapping[int, tuple[str, str]],
) -> str | None:
    outcome = research.get(gap.id)
    kind, draft = assist.get(gap.id, (None, None))
    note = kind == lens_assist.NOTE
    if gap.status == "researched":
        return MARK_RESEARCHING if outcome in (None, jobs.RUNNING) else MARK_RESEARCHED
    if gap.status == "done":
        if draft == "written":
            return MARK_DRAFTED if note else MARK_APPLIED
        return MARK_ADOPTED if outcome == jobs.ADOPTED else MARK_DONE
    if gap.status == "dismissed":
        return MARK_DISMISSED
    if gap.status == "open":
        if not _live(message, gap):
            return MARK_MOVED
        if draft == "queued":
            return MARK_DRAFTING if note else MARK_APPLYING
        if draft in ("ready", "writing"):
            return MARK_DRAFT_READY if note else MARK_APPLY_READY
        # Back from a research that found nothing, or whose cards were
        # declined: its row is live again, without «исследовать».
        return MARK_RESEARCH_SPENT if outcome == jobs.SPENT else None
    return MARK_CLOSED


def _item(
    number: int,
    message: lens.GardenMessage,
    gap: lens.MessageGap,
    research: Mapping[int, str],
    assist: Mapping[int, tuple[str, str]],
    detail_cap: int | None,
    title_cap: int | None,
) -> list[str]:
    head = f"{number}. " + _gap_line(gap.kind, gap.titles, gap.title, title_cap)
    if gap.reopened:
        head += AGAIN_MARK
    lines = [head]
    if detail_cap != 0 and _one_line(gap.detail):
        lines.append(_cap(gap.detail, detail_cap))
    mark = _mark(message, gap, research, assist)
    if mark is not None:
        lines.append(mark)
    return lines


def _compose(
    message: lens.GardenMessage,
    research: Mapping[int, str],
    assist: Mapping[int, tuple[str, str]],
    detail_cap: int | None,
    title_cap: int | None,
) -> str:
    lines = [
        HEADER_LINE.format(week=message.iso_week),
        COUNTS_LINE.format(
            new=message.new, reopened=message.reopened, older=message.older_open
        ),
    ]
    if message.report_path:
        lines.append(REPORT_LINE.format(path=message.report_path))
    if detail_cap is not None or title_cap is not None:
        lines.append(SHORTENED_LINE if message.report_path else SHORTENED_NO_REPORT_LINE)
    for number, gap in enumerate(message.gaps, start=1):
        lines.append("")
        lines.extend(_item(number, message, gap, research, assist, detail_cap, title_cap))
    return "\n".join(lines)


def render(
    message: lens.GardenMessage,
    *,
    research: Mapping[int, str] | None = None,
    assist: Mapping[int, tuple[str, str]] | None = None,
    limit: int = MESSAGE_LIMIT,
) -> str:
    """The message's text, at most `limit` characters.

    `research` is `jobs.lens_job_outcomes()` (gap id -> where its
    research stands), for the L4 marks; a gap absent from it was never
    researched. `assist` is `lens.assist_states()` (gap id -> its newest
    draft's kind and status), for the L6a marks.

    Whole when it fits; otherwise details are shortened, then left out,
    and titles shortened, in the steps `_SHORTENING` lists, with a line
    saying so. Only a run with dozens of long-titled gaps could still
    overflow after the last step; that is cut at the limit rather than
    left unsent. Pure: the same state renders the same text, so a
    replayed tap's edit is a no-op (app/tg/send.py's `edit_keyboard`)."""
    research = research or {}
    assist = assist or {}
    text = ""
    for detail_cap, title_cap in _SHORTENING:
        text = _compose(message, research, assist, detail_cap, title_cap)
        if len(text) <= limit:
            return text
    return text[: limit - 1] + ELLIPSIS


def callback_data(action: str, gap_id: int, epoch: str) -> str:
    """`lg:<d|n|r|a|x|k|p|s|w|q>:<gap id>:<epoch>`."""
    return f"{CALLBACK_PREFIX}{action}:{gap_id}:{epoch}"


def keyboard(
    message: lens.GardenMessage,
    epoch: str,
    *,
    research_on: bool = False,
    research: Mapping[int, str] | None = None,
    apply_on: bool = False,
    draft_on: bool = False,
    assist: Mapping[int, tuple[str, str]] | None = None,
) -> InlineKeyboardMarkup | None:
    """The rows of every gap still live on this message, numbered as in
    the text: «N · сделал» / «N · не нужно»; then (L6a) «N · проверить»,
    beside it «N · применить» for a `link` gap when `apply_on`, or «N ·
    набросать» for a `missing_note` gap when `draft_on`, while no draft
    of it is queued, ready or being written (`assist`,
    `lens.assist_states()`); and (L4) a row «N · исследовать» when
    `research_on`, the gap's kind is researchable, it has never been
    researched (it is not in `research`, `jobs.lens_job_outcomes()`) and
    no draft of it is live. A done gap this message carries keeps one
    row, «N · проверить». None when no row is left, which removes the
    keyboard.

    Telegram takes at most KEYBOARD_MAX_BUTTONS buttons: past that (a
    message carrying a score of gaps), the later gaps keep «сделал» /
    «не нужно» and lose the rest, which the Mini App still offers."""
    research = research or {}
    assist = assist or {}
    # Per gap: (its «сделал» / «не нужно» row, its other rows).
    groups: list[tuple[list[list[InlineKeyboardButton]], list[list[InlineKeyboardButton]]]] = []
    for number, gap in enumerate(message.gaps, start=1):
        check = InlineKeyboardButton(
            text=CHECK_BUTTON.format(n=number), callback_data=callback_data("k", gap.id, epoch)
        )
        if not _live(message, gap):
            if gap.status == "done" and _checkable(message, gap):
                groups.append(([], [[check]]))
            continue
        rows: list[list[InlineKeyboardButton]] = []
        extra: list[list[InlineKeyboardButton]] = []
        groups.append((rows, extra))
        rows.append(
            [
                InlineKeyboardButton(
                    text=DONE_BUTTON.format(n=number),
                    callback_data=callback_data("d", gap.id, epoch),
                ),
                InlineKeyboardButton(
                    text=DISMISS_BUTTON.format(n=number),
                    callback_data=callback_data("n", gap.id, epoch),
                ),
            ]
        )
        live_draft = assist.get(gap.id, (None, None))[1] in lens.DRAFT_LIVE
        second = [check]
        draft_kind = lens.DRAFT_KINDS.get(gap.kind)
        if not live_draft and draft_kind == lens_assist.LINK and apply_on:
            second.append(
                InlineKeyboardButton(
                    text=APPLY_BUTTON.format(n=number),
                    callback_data=callback_data("p", gap.id, epoch),
                )
            )
        elif not live_draft and draft_kind == lens_assist.NOTE and draft_on:
            second.append(
                InlineKeyboardButton(
                    text=DRAFT_BUTTON.format(n=number),
                    callback_data=callback_data("s", gap.id, epoch),
                )
            )
        extra.append(second)
        if (
            research_on
            and gap.kind in lens.RESEARCHABLE_KINDS
            and gap.id not in research
            and not live_draft
        ):
            extra.append(
                [
                    InlineKeyboardButton(
                        text=RESEARCH_BUTTON.format(n=number),
                        callback_data=callback_data("r", gap.id, epoch),
                    )
                ]
            )
    total = sum(len(row) for main, extra in groups for row in (*main, *extra))
    for _main, extra in reversed(groups):
        if total <= KEYBOARD_MAX_BUTTONS:
            break
        total -= sum(len(row) for row in extra)
        extra.clear()
    rows = [row for main, extra in groups for row in (*main, *extra)]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def _markup(
    message: lens.GardenMessage,
    epoch: str,
    settings: Settings,
    research: Mapping[int, str],
    assist: Mapping[int, tuple[str, str]],
) -> InlineKeyboardMarkup | None:
    """`keyboard` with the switches read from `settings`."""
    return keyboard(
        message,
        epoch,
        research_on=research_on(settings),
        research=research,
        apply_on=lens_assist.apply_on(settings),
        draft_on=lens_assist.draft_on(settings),
        assist=assist,
    )


# --- L4: a research's result message -------------------------------------------------


def _source(card) -> str:
    """«domain · kind; подтверждает other-domain»: where a card came from,
    what kind of source that is, and whether another publisher's page
    agreed or disagreed. Domains are set by code from the fetched pages."""
    source = card.domain
    if card.tier:
        source += RESULT_TIER.format(tier=card.tier)
    check = RESULT_CORROBORATION.get(card.corroboration or "")
    if check and card.corroborating_domain:
        source += check.format(domain=card.corroborating_domain)
    return source


def _result_compose(
    gap: lens.ResearchGap, cards, hidden: int, card_cap: int, title_cap: int | None
) -> str:
    lines = [RESULT_HEADER, _gap_line(gap.kind, gap.titles, gap.title, title_cap)]
    shown = list(cards)[:RESULT_MAX_CARDS]
    for card in shown:
        lines.append(RESULT_CARD_LINE.format(text=_cap(card.text, card_cap), source=_source(card)))
    if len(cards) > len(shown):
        lines.append(RESULT_MORE_LINE.format(n=len(cards) - len(shown)))
    if hidden:
        lines.append(RESULT_HIDDEN_LINE.format(n=hidden))
    return "\n".join(lines)


def render_result(
    gap: lens.ResearchGap, cards, hidden: int, *, limit: int = MESSAGE_LIMIT
) -> str:
    """A research's result message (the owner's amendment (b)): the gap
    line, up to `RESULT_MAX_CARDS` «• card text (source)» lines (`_source`; the
    rest counted: «в Inbox» writes every visible card), and «скрыто: H»
    for cards hidden as high risk. Card text is web-derived and one
    line; it is shortened first, then the titles. Plain text, like every
    message this bot sends: nothing in it is parsed as markup."""
    text = ""
    for card_cap, title_cap in _RESULT_SHORTENING:
        text = _result_compose(gap, cards, hidden, card_cap, title_cap)
        if len(text) <= limit:
            return text
    return text[: limit - 1] + ELLIPSIS


def render_spent(gap: lens.ResearchGap, error_code: str | None = None, domains=()) -> str:
    """The short message for a research that found nothing: it failed
    (`error_code`, said in research's words with PACKET_LENS's sites,
    `domains`), went stale, found no card, or every card was hidden."""
    if error_code:
        last = RESULT_FAILED_LINE.format(
            error=research_ui.error_phrase(error_code, packet=jobs.LENS, domains=domains)
        )
    else:
        last = RESULT_NOTHING_LINE
    return "\n".join((RESULT_HEADER, _gap_line(gap.kind, gap.titles, gap.title, 60), last))


def result_keyboard(gap_id: int, epoch: str) -> InlineKeyboardMarkup:
    """«в Inbox» (`lg:a:`) and «не нужно» (`lg:x:`), one row."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=ADOPT_BUTTON, callback_data=callback_data("a", gap_id, epoch)),
                InlineKeyboardButton(text=DECLINE_BUTTON, callback_data=callback_data("x", gap_id, epoch)),
            ]
        ]
    )


def with_outcome(text: str, outcome: str | None) -> str:
    """The result message after a tap: its text as sent, with `outcome`
    as the last line (replacing an earlier outcome line, so a replayed
    tap renders the same text)."""
    lines = (text or "").splitlines()
    while lines and lines[-1] in (*_RESULT_OUTCOMES, *_LINK_CARD_OUTCOMES):
        lines.pop()
    body = "\n".join(lines)
    tail = "\n" + outcome if outcome else ""
    if len(body) + len(tail) > MESSAGE_LIMIT:
        body = body[: MESSAGE_LIMIT - 1 - len(tail)] + ELLIPSIS
    return body + tail


# --- L6a: the link card ---------------------------------------------------------------


def _link_compose(card: lens.DraftCard, title_cap: int | None) -> str:
    lines = [LINK_HEADER, _gap_line(card.gap_kind, card.gap_titles, card.gap_title, title_cap)]
    if card.status == "ready" and card.text and len(card.note_titles) == 2:
        first, second = (_cap(t, title_cap) for t in card.note_titles)
        lines.append(LINK_INTRO)
        lines.append(LINK_ITEM.format(other=second, line=card.text, note=first))
        lines.append(LINK_ITEM.format(other=first, line=card.text, note=second))
        lines.append(LINK_CONFIRM)
    else:
        lines.append(LINK_FAILED_LINE.format(error=assist_error(card.error_code)))
    return "\n".join(lines)


def assist_error(code: str | None) -> str:
    """Why a line was not made, in plain words (`ASSIST_ERRORS`, else
    research's phrase), followed by its code, so a screenshot can be
    matched with the logs (they carry the draft's id and the same code,
    and a provider failure's exception type)."""
    phrase = ASSIST_ERRORS.get(code or "") or research_ui.error_phrase(code)
    if code and research_ui.CODE_SHAPE.fullmatch(code) and code not in phrase:
        phrase += f" (код: {code})"
    return phrase


def render_link_card(card: lens.DraftCard, *, limit: int = MESSAGE_LIMIT) -> str:
    """The card «применить» leads to (L6a): the gap line, then the
    sentence as it will read in each note (at the end of its text, or
    under «Мостики»), and «Точно?»; or, for a
    draft that failed, why. The line is the model's, already cleaned and
    made inert (app/core/lens_assist.py); titles are shortened if the
    card would not fit. Plain text, like every message this bot sends."""
    text = ""
    for title_cap in (None, 120, 60, 30):
        text = _link_compose(card, title_cap)
        if len(text) <= limit:
            return text
    return text[: limit - 1] + ELLIPSIS


def link_keyboard(gap_id: int, epoch: str) -> InlineKeyboardMarkup:
    """«Да, записать» (`lg:w:`) and «Нет» (`lg:q:`), one row."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=WRITE_BUTTON, callback_data=callback_data("w", gap_id, epoch)),
                InlineKeyboardButton(text=DISCARD_BUTTON, callback_data=callback_data("q", gap_id, epoch)),
            ]
        ]
    )


# --- L6a: the drafted note's card -----------------------------------------------------

# The preview's steps: (body cap, title cap), None meaning whole.
_DRAFT_SHORTENING = ((None, None), (3000, 120), (1500, 60), (600, 30))


def draft_name(card: lens.DraftCard) -> str:
    """The name the note will have in the inbox, without `.md`: the
    missing title, as app/core/echo_write.py names it (vaultd may add
    « 2» when the name is taken)."""
    name = echo_note.note_name(
        gap_id=card.gap_id, kind=card.gap_kind, title=card.gap_title, titles=card.note_titles
    )
    return name.removesuffix(".md")


def _draft_compose(card: lens.DraftCard, body_cap: int | None, title_cap: int | None) -> str:
    lines = [DRAFT_HEADER, _gap_line(card.gap_kind, card.gap_titles, card.gap_title, title_cap)]
    if card.status == "ready" and card.text:
        body = card.text
        if body_cap is not None and len(body) > body_cap:
            body = body[: max(body_cap - 1, 0)].rstrip() + ELLIPSIS
        lines += ["", body, ""]
        lines.append(DRAFT_WRITE_LINE.format(name=_cap(draft_name(card), title_cap)))
    else:
        lines.append(DRAFT_FAILED_LINE.format(error=assist_error(card.error_code)))
    return "\n".join(lines)


def render_draft_card(card: lens.DraftCard, *, limit: int = MESSAGE_LIMIT) -> str:
    """The card «набросать» leads to (L6a): the gap line, the drafted
    note as it will read (its body; the note adds the notice and the
    lens links), and the name it will have in the inbox; or, for a draft
    that failed, why. The body is the model's, already checked
    (app/core/lens_assist.py's `clean_draft`); it is shortened first,
    then the titles, if the card would not fit. Plain text, like every
    message this bot sends."""
    text = ""
    for body_cap, title_cap in _DRAFT_SHORTENING:
        text = _draft_compose(card, body_cap, title_cap)
        if len(text) <= limit:
            return text
    return text[: limit - 1] + ELLIPSIS


def draft_keyboard(gap_id: int, epoch: str) -> InlineKeyboardMarkup:
    """«в Inbox» (`lg:w:`) and «не нужно» (`lg:q:`), one row: the same
    letters as the link card's, since a gap has one live draft."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=ADOPT_BUTTON, callback_data=callback_data("w", gap_id, epoch)),
                InlineKeyboardButton(text=DECLINE_BUTTON, callback_data=callback_data("q", gap_id, epoch)),
            ]
        ]
    )


def render_card(card: lens.DraftCard) -> str:
    """A draft's card, by its kind."""
    return render_draft_card(card) if card.kind == lens_assist.NOTE else render_link_card(card)


# --- sending ---------------------------------------------------------------------


def held(settings: Settings, clock: Clock, user_state) -> str | None:
    """Why the message may not go out right now, or None when it may.

    `off`: LENS_GARDEN_ENABLED. `quiet`: `may_report_now` (a pause,
    /quiet, quiet hours). `welfare`: under WELFARE_COOLDOWN_H since the
    welfare trigger, as the outbound gate holds WEEKLY_REVIEW -- a
    weekly list of things to do about the lens is discretionary in the
    same way the review is. L4's result messages wait for the same."""
    if not settings.LENS_GARDEN_ENABLED:
        return HELD_OFF
    if not may_report_now(settings, clock, user_state):
        return HELD_QUIET
    welfare_at = user_state.welfare_at
    if welfare_at is not None and clock.now_utc() - welfare_at < datetime.timedelta(
        hours=settings.WELFARE_COOLDOWN_H
    ):
        return HELD_WELFARE
    return None


async def send_pending(sessionmaker, bot: Bot, settings: Settings, clock: Clock) -> bool:
    """Send the latest run's message if it is unsent and nothing holds it;
    True iff a message went out.

    A run with no gap to show (every proposal deduped, nothing reopened)
    is marked sent without a message: a header with nothing to tap is
    not worth a notification, and /lens and the report already show the
    run. The send comes first, then the mark and its commit, each gap
    stamped with the message's id -- which is what makes its buttons
    live (app/vault/lens.py's `decide_gap`)."""
    if not settings.LENS_GARDEN_ENABLED:
        return False
    async with sessionmaker() as session:
        message = await lens.unsent_run(session)
        if message is None:
            return False
        if not message.gaps:
            await lens.mark_run_sent(session, message.run_id, None, now=clock.now_utc())
            await session.commit()
            logger.info(
                "lens garden message skipped",
                extra={"garden_run_id": message.run_id, "event": "empty"},
            )
            return False
        user_state = await get_state(session)
        reason = held(settings, clock, user_state)
        chat_id, epoch = user_state.chat_id, user_state.vault_epoch
        research = await jobs.lens_job_outcomes(session)
        assist = await lens.assist_states(session)
    if reason is not None:
        # Logged only while a run is waiting, not on every idle pass.
        logger.info(
            "lens garden message held",
            extra={"garden_run_id": message.run_id, "event": reason},
        )
        return False
    message_id = await send_keyboard(
        bot,
        chat_id,
        render(message, research=research, assist=assist),
        _markup(message, epoch, settings, research, assist),
    )
    async with sessionmaker() as session:
        await lens.mark_run_sent(
            session,
            message.run_id,
            message_id,
            gap_ids=[gap.id for gap in message.gaps],
            now=clock.now_utc(),
        )
        await session.commit()
    return True


async def send_research_results(
    sessionmaker,
    bot: Bot,
    settings: Settings,
    clock: Clock,
    *,
    client_factory: Callable[[Settings], VaultClient] | None = None,
) -> int:
    """Send every finished lens research's result message that nothing
    holds (the owner's amendment (b)); returns how many went out.

    First an inbox write whose answer was lost and that no tap will
    replay any more (its gap resolved by a recheck, reopened or gone) is
    settled with vaultd (`echo_write.settle_orphans`), a result message
    whose cards all expired untapped gives its gap back
    (`_close_spent_results`, settling such a write first), and a lens job unfinished after
    `jobs.LENS_STALE_DAYS` fails as stale (idle may be off: the gap must
    not wait forever), so it is sent below like any spent job. Then each finished, unsent job
    (`jobs.unsent_lens_results`, oldest first):

    - its gap gone, or no longer `researched` (a recheck resolved it
      meanwhile): marked offered, nothing sent;
    - `READY`: the result message with «в Inbox» / «не нужно»; the gap
      records the message's id, which is what makes those buttons live
      (`lens.research_target`);
    - `SPENT`: «ничего не нашлось», and the gap goes back to open with
      its garden row (`lens.reopen_researched`); the garden message is
      re-rendered to show it.

    The same holds as the garden message (`held`). Out of character like
    it: no Outbound row, no counters. The send comes first, then
    `offered_at` and the gap's update in one commit: a crash between
    them sends the result twice, and the first copy's buttons are then
    stale. A failed send propagates to the worker's hook, and the next
    pass retries the rest."""
    if not settings.LENS_GARDEN_ENABLED:
        return 0
    # Looked up per call, not bound at import (tests swap the factory).
    client_factory = client_factory or VaultClient.from_settings
    await _settle_orphans(sessionmaker, settings, clock, client_factory)
    await _close_spent_results(sessionmaker, bot, settings, clock, client_factory)
    now = clock.now_utc()
    async with sessionmaker() as session:
        if await jobs.fail_stale_lens_jobs(session, now):
            await session.commit()
        results = await jobs.unsent_lens_results(session)
        if not results:
            return 0
        gaps = await lens.research_gaps(
            session, [result.gap_id for result in results if result.gap_id is not None]
        )
        orphans = [
            result.job_id
            for result in results
            if result.gap_id is None
            or result.gap_id not in gaps
            or gaps[result.gap_id].status != "researched"
        ]
        if orphans:
            await jobs.mark_offered(session, orphans, now)
            await session.commit()
            logger.info(
                "lens research result dropped", extra={"count": len(orphans), "event": "gap_gone"}
            )
        pending = [result for result in results if result.job_id not in orphans]
        if not pending:
            return 0
        user_state = await get_state(session)
        reason = held(settings, clock, user_state)
        chat_id, epoch = user_state.chat_id, user_state.vault_epoch
    if reason is not None:
        logger.info(
            "lens research result held", extra={"count": len(pending), "event": reason}
        )
        return 0
    sent = 0
    for result in pending:
        gap = gaps[result.gap_id]
        if result.outcome == jobs.READY:
            text = render_result(gap, result.cards, result.hidden)
            markup = result_keyboard(gap.id, epoch)
        else:
            text = render_spent(gap, result.error_code, settings.PACKET_LENS)
            markup = None
        message_id = await send_keyboard(bot, chat_id, text, markup)
        async with sessionmaker() as session:
            await jobs.mark_offered(session, [result.job_id], clock.now_utc())
            if result.outcome == jobs.READY:
                await lens.mark_research_sent(session, gap.id, message_id)
            else:
                await lens.reopen_researched(session, gap.id)
            await session.commit()
        sent += 1
        logger.info(
            "lens research result sent",
            extra={
                "job_id": result.job_id,
                "event": result.outcome,
                "cards": len(result.cards),
                "count": result.hidden,
            },
        )
        if result.outcome != jobs.READY:
            await _refresh_garden(sessionmaker, bot, settings, gap.id)
    return sent


async def send_assist_results(
    sessionmaker,
    bot: Bot,
    settings: Settings,
    clock: Clock,
    *,
    client_factory: Callable[[Settings], VaultClient] | None = None,
) -> int:
    """Send every finished «применить» or «набросать» draft's card that
    nothing holds (L6a); returns how many went out.

    First drafts left untapped for `lens.DRAFT_TTL_DAYS` expire, and
    their cards lose their keyboards; a queued draft whose job never
    finished fails; Echo writes whose answer was lost and that no tap
    reaches any more are settled with vaultd (`_settle_orphans`). Then
    each ready or failed draft not yet offered (`lens.unsent_drafts`):

    - its gap no longer open (marked done or not needed, or resolved by
      a recheck meanwhile): the draft goes stale, nothing is sent;
    - ready: the link card, with «Да, записать» / «Нет», or the drafted
      note's preview, with «в Inbox» / «не нужно»; the draft records the
      card's id, which is what makes those buttons live
      (`lens.draft_target`);
    - failed: one line saying why (`assist_error`), no keyboard;
    - ready, but its kind switched off since (`lens_assist.kind_on`):
      not sent; it waits for the switch, or expires.

    The same holds as the garden message (`held`); a held card waits
    for the next pass. The send comes first, then `offered_at`: a crash
    between them sends the card twice, and the first copy's buttons are
    then stale. Each card re-renders the garden message, so the item
    reads the truth. A failed send propagates to the worker's hook."""
    if not settings.LENS_GARDEN_ENABLED:
        return 0
    client_factory = client_factory or VaultClient.from_settings
    now = clock.now_utc()
    async with sessionmaker() as session:
        expired = await lens.expire_drafts(session, now)
        await session.commit()
        chat_id = (await get_state(session)).chat_id if expired else None
    for draft_id, gap_id, card_id in expired:
        logger.info("lens draft expired", extra={"lens_gap_draft_id": draft_id, "event": "expired"})
        if card_id is not None:
            try:
                await _drop_keyboard(bot, chat_id, card_id)
            except Exception as exc:  # noqa: BLE001 - the draft is already expired
                logger.warning(
                    "lens draft keyboard not removed", extra={"event": type(exc).__name__}
                )
        await _refresh_garden(sessionmaker, bot, settings, gap_id)
    await _settle_orphans(sessionmaker, settings, clock, client_factory)
    async with sessionmaker() as session:
        cards = await lens.unsent_drafts(session)
        if not cards:
            return 0
        closed = [card for card in cards if not card.gap_open]
        for card in closed:
            await lens.finish_draft(session, card.draft_id, "stale", now)
            await lens.mark_draft_sent(session, card.draft_id, None, now)
        if closed:
            await session.commit()
            logger.info("lens draft dropped", extra={"count": len(closed), "event": "gap_closed"})
        # A ready card whose kind is switched off waits unsent: its
        # confirm could only answer OFF_ANSWER. A failed one still goes.
        off = {
            card.draft_id
            for card in cards
            if card.gap_open and card.status == "ready" and not lens_assist.kind_on(settings, card.kind)
        }
        if off:
            logger.info("lens draft held", extra={"count": len(off), "event": HELD_OFF})
        pending = [card for card in cards if card.gap_open and card.draft_id not in off]
        if not pending:
            return 0
        user_state = await get_state(session)
        reason = held(settings, clock, user_state)
        chat_id, epoch = user_state.chat_id, user_state.vault_epoch
    if reason is not None:
        logger.info("lens draft held", extra={"count": len(pending), "event": reason})
        return 0
    sent = 0
    for card in pending:
        markup = None
        if card.status == "ready":
            keys = draft_keyboard if card.kind == lens_assist.NOTE else link_keyboard
            markup = keys(card.gap_id, epoch)
        message_id = await send_keyboard(bot, chat_id, render_card(card), markup)
        async with sessionmaker() as session:
            await lens.mark_draft_sent(session, card.draft_id, message_id, clock.now_utc())
            await session.commit()
        sent += 1
        logger.info(
            "lens draft sent",
            extra={"lens_gap_draft_id": card.draft_id, "event": card.error_code or card.status},
        )
        await _refresh_garden(sessionmaker, bot, settings, card.gap_id)
    return sent


async def close_assist_card(sessionmaker, bot: Bot, gap_id: int) -> None:
    """Drop the keyboard of the gap's newest draft card (a link line or a
    drafted note), after the Mini App decided its draft (Знания › Сад) or
    a «проверить» closed its gap: its buttons could only answer
    «Устарело». Best effort, as `refresh_garden`."""
    try:
        async with sessionmaker() as session:
            card_id = await lens.draft_card_message(session, gap_id)
            chat_id = (await get_state(session)).chat_id
        if card_id is not None:
            await _drop_keyboard(bot, chat_id, card_id)
    except Exception as exc:  # noqa: BLE001 - the card is secondary
        logger.warning("lens draft card not closed", extra={"event": type(exc).__name__})


async def _settle_orphans(
    sessionmaker, settings: Settings, clock: Clock, client_factory
) -> int:
    """Unconfirmed Echo writes (an inbox note, L6a's link line) no tap
    reaches any more (app/core/echo_write.py's `settle_open`): each is confirmed if vaultd holds it
    -- so `/lens undo` can take it back -- or deleted if not. A vault
    that does not answer leaves them for the next pass. Returns how many
    were settled."""
    async with sessionmaker() as session:
        rows = await echo_write.orphan_rows(session, clock.now_utc())
        if not rows:
            return 0
        client = client_factory(settings)
        settled = 0
        for row in rows:
            if await echo_write.settle_open(session, client, clock, row) != echo_write.UNAVAILABLE:
                settled += 1
    return settled


async def _close_spent_results(
    sessionmaker, bot: Bot, settings: Settings, clock: Clock, client_factory
) -> int:
    """Result messages whose cards all expired untapped (sweeps expire a
    lens card `RESEARCH_CARD_TTL_DAYS` after its message went out): the
    gap would otherwise stay `researched` for good, with no row in the
    garden message and buttons that can only answer «Карточек не
    осталось». Each goes back to open, as a spent research does, its
    result message loses its keyboard, and the garden message is
    re-rendered. Only gaps whose result message was sent
    (`research_message_id`): an unsent spent job is `send_research_results`'
    to report. No hold applies: nothing new is sent, and an edit makes no
    sound. A gap with an unconfirmed inbox write (a «в Inbox» whose answer
    was lost, its cards expired since) is settled with vaultd first: if
    the note exists the gap is done, not reopened, and if the vault does
    not answer the gap waits for the next pass. Returns how many."""
    async with sessionmaker() as session:
        outcomes = await jobs.lens_job_outcomes(session)
        spent = [gap_id for gap_id, outcome in outcomes.items() if outcome == jobs.SPENT]
        if not spent:
            return 0
        stuck = [
            gap
            for gap in (await lens.research_gaps(session, spent)).values()
            if gap.status == "researched" and gap.research_message_id is not None
        ]
        closed = []
        for gap in stuck:
            row = await echo_write.open_row(session, gap.id)
            if row is not None:
                settled = await echo_write.settle_open(
                    session, client_factory(settings), clock, row
                )
                if settled == echo_write.UNAVAILABLE:
                    continue
                if settled == echo_write.OK:
                    # The note was written after all: the gap is done.
                    closed.append(gap)
                    continue
            if await lens.reopen_researched(session, gap.id):
                closed.append(gap)
        await session.commit()
        chat_id = (await get_state(session)).chat_id if closed else None
    for gap in closed:
        logger.info("lens research result expired", extra={"event": "expired"})
        try:
            await bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=gap.research_message_id, reply_markup=None
            )
        except Exception as exc:  # noqa: BLE001 - the gap is already reopened
            logger.warning(
                "lens research keyboard not removed",
                extra={"event": type(exc).__name__},
            )
        await _refresh_garden(sessionmaker, bot, settings, gap.id)
    return len(closed)


async def _refresh_garden(sessionmaker, bot: Bot, settings: Settings, gap_id: int) -> None:
    """Re-render the garden message that carries this gap, after its
    research or its draft changed what the item should say (a result
    adopted, declined or spent; a line ready, written or declined). The gap's run is the one whose message carries
    it: a researched gap is never moved to a later run. Best effort: a
    failed edit is logged by type and the next tap on that message
    re-renders it anyway."""
    try:
        async with sessionmaker() as session:
            known = {gap.id: gap for gap in await lens.known_gaps(session)}
            gap = known.get(gap_id)
            if gap is None:
                return
            state = await lens.run_message_state(session, gap.garden_run_id)
            if state is None or state.tg_message_id is None:
                return
            research = await jobs.lens_job_outcomes(session)
            assist = await lens.assist_states(session)
            user_state = await get_state(session)
        await edit_keyboard(
            bot,
            user_state.chat_id,
            state.tg_message_id,
            render(state, research=research, assist=assist),
            _markup(state, user_state.vault_epoch, settings, research, assist),
        )
    except Exception as exc:  # noqa: BLE001 - the garden message is secondary
        logger.warning(
            "lens garden refresh failed", extra={"event": type(exc).__name__}
        )


# The Mini App's Знания › Сад (app/web/miniapp_knowledge.py) re-renders
# the garden message after its own taps, through the same function.
refresh_garden = _refresh_garden


# --- the `lg:` callback ----------------------------------------------------------


def parse_callback(data: str | None) -> tuple[str, int, str] | None:
    """(action, gap id, epoch) -- the action one of `done`, `dismissed`,
    `research`, `adopt`, `decline`, `check`, `apply`, `draft`, `write`,
    `discard` -- or None for anything else."""
    match = CALLBACK_RE.fullmatch(data or "")
    if match is None:
        return None
    gap_id = int(match.group(2))
    if not 0 < gap_id <= _MAX_ID:
        return None
    return _ACTIONS[match.group(1)], gap_id, match.group(3)


async def _garden_view(session, message_id: int):
    """This message's run as it reads now, the research outcomes, the
    drafts' states, and the current epoch; the state is None when the
    message is not a run's."""
    run_id = await lens.message_run_id(session, message_id)
    state = await lens.run_message_state(session, run_id) if run_id is not None else None
    research = await jobs.lens_job_outcomes(session) if state is not None else {}
    assist = await lens.assist_states(session) if state is not None else {}
    current_epoch = (await get_state(session)).vault_epoch
    return state, research, assist, current_epoch


async def handle_callback(
    sessionmaker,
    bot: Bot,
    clock: Clock,
    *,
    settings: Settings,
    callback_id: str,
    chat_id: int,
    message_id: int,
    data: str,
    message_text: str | None = None,
    client_factory: Callable[[Settings], VaultClient] = VaultClient.from_settings,
) -> None:
    """A tap on «N · сделал», «N · не нужно» or «N · исследовать» on a
    garden message, or on «в Inbox» / «не нужно» on a research's result
    message (L4; `message_text` is that message's text as Telegram hands
    it back, which the edit keeps); L6a's «N · проверить», «N ·
    применить» and «N · набросать», and the confirm or decline on a
    draft's card.

    `lens.decide_gap` moves an open gap that this very message carries
    to done or dismissed; anything else -- a malformed press, a wrong
    epoch, a replay, a gap decided or reopened into a later run's
    message -- is stale and answers «Устарело». Either way, when the
    press came from a run's message, that message is re-rendered from
    the database and edited in place: the tapped item gains its mark and
    loses its row, and a stale press leaves it as the truth says
    (`edit_keyboard` swallows the no-op edit)."""
    parsed = parse_callback(data)
    if parsed is None:
        logger.info("lens garden press", extra={"event": "malformed"})
        await answer_callback(bot, callback_id, STALE_ANSWER)
        return
    action, gap_id, epoch = parsed
    if action == RESEARCH:
        await _handle_research(
            sessionmaker, bot, clock, settings, callback_id=callback_id, chat_id=chat_id,
            message_id=message_id, gap_id=gap_id, epoch=epoch,
        )
        return
    if action == CHECK:
        await _handle_check(
            sessionmaker, bot, clock, settings, callback_id=callback_id, chat_id=chat_id,
            message_id=message_id, gap_id=gap_id, epoch=epoch,
        )
        return
    if action in (APPLY, DRAFT):
        await _handle_assist(
            sessionmaker, bot, clock, settings, client_factory,
            kind=lens_assist.LINK if action == APPLY else lens_assist.NOTE,
            callback_id=callback_id, chat_id=chat_id, message_id=message_id,
            gap_id=gap_id, epoch=epoch,
        )
        return
    if action in (WRITE, DISCARD):
        await _handle_draft_card(
            sessionmaker, bot, clock, settings, client_factory, action=action,
            callback_id=callback_id, chat_id=chat_id, message_id=message_id,
            gap_id=gap_id, epoch=epoch, message_text=message_text,
        )
        return
    if action in (ADOPT, DECLINE):
        await _handle_result(
            sessionmaker, bot, clock, settings, client_factory, action=action,
            callback_id=callback_id, chat_id=chat_id, message_id=message_id,
            gap_id=gap_id, epoch=epoch, message_text=message_text,
        )
        return
    async with sessionmaker() as session:
        outcome = await lens.decide_gap(
            session, gap_id, epoch, action, clock.now_utc(), message_id=message_id
        )
        await session.commit()
        state, research, assist, current_epoch = await _garden_view(session, message_id)
    if outcome == "ok":
        await answer_callback(
            bot, callback_id, DONE_ANSWER if action == DONE else DISMISSED_ANSWER
        )
    else:
        await answer_callback(bot, callback_id, STALE_ANSWER)
    if state is None:
        return
    await edit_keyboard(
        bot,
        chat_id,
        message_id,
        render(state, research=research, assist=assist),
        _markup(state, current_epoch, settings, research, assist),
    )


async def _handle_research(
    sessionmaker,
    bot: Bot,
    clock: Clock,
    settings: Settings,
    *,
    callback_id: str,
    chat_id: int,
    message_id: int,
    gap_id: int,
    epoch: str,
) -> None:
    """«N · исследовать» (the L4 spec section 1): one transaction.
    `lens.request_research` moves the open gap this message carries to
    `researched` (stale otherwise: a wrong epoch, a replay, a `link`
    gap, a gap already researched once), then `jobs.enqueue_lens_study`
    queues the job with /study's checks, in /study's order and with its
    quota, spent here at the tap. A refusal rolls both back, so the gap
    stays open: «Исследования выключены.» (a switch off, or an empty
    PACKET_LENS), or /study's quota and budget texts. Nothing else is
    sent: the result comes as its own message once the job finishes
    (`send_research_results`)."""
    code = None
    async with sessionmaker() as session:
        timezone = (await get_state(session)).timezone
        outcome = await lens.request_research(
            session, gap_id, epoch, clock.now_utc(), message_id=message_id
        )
        if outcome == "ok":
            _job_id, code = await jobs.enqueue_lens_study(
                session, settings, clock, gap_id=gap_id, timezone=timezone
            )
        if outcome == "ok" and code is None:
            await session.commit()
        else:
            await session.rollback()
        state, research, assist, current_epoch = await _garden_view(session, message_id)
    if outcome != "ok":
        answer, event = STALE_ANSWER, "stale"
    elif code is not None:
        answer, event = STUDY_REFUSALS.get(code, RESEARCH_DISABLED), code
    else:
        answer, event = RESEARCH_ANSWER, "researched"
    logger.info("lens garden press", extra={"event": event})
    await answer_callback(bot, callback_id, answer)
    if state is None:
        return
    await edit_keyboard(
        bot,
        chat_id,
        message_id,
        render(state, research=research, assist=assist),
        _markup(state, current_epoch, settings, research, assist),
    )


async def _handle_check(
    sessionmaker,
    bot: Bot,
    clock: Clock,
    settings: Settings,
    *,
    callback_id: str,
    chat_id: int,
    message_id: int,
    gap_id: int,
    epoch: str,
) -> None:
    """«N · проверить» (L6a): app/core/lens_assist.py's `check_gap`, the
    gap's recheck now, in code -- nothing is sent anywhere and nothing is
    written to the vault. The answer says what it found
    (`CHECK_ANSWERS`), and the message is re-rendered: a closed gap
    loses its rows, a reopened one gets them back. A gap it closed also
    loses its draft's card keyboard, if one is out."""
    async with sessionmaker() as session:
        outcome = await lens_assist.check_gap(
            session, clock, gap_id, epoch=epoch, message_id=message_id
        )
        state, research, assist, current_epoch = await _garden_view(session, message_id)
    logger.info("lens garden press", extra={"event": "check_" + outcome})
    await answer_callback(bot, callback_id, CHECK_ANSWERS.get(outcome, STALE_ANSWER))
    if outcome in ("resolved", "gone"):
        await close_assist_card(sessionmaker, bot, gap_id)
    if state is None:
        return
    await edit_keyboard(
        bot,
        chat_id,
        message_id,
        render(state, research=research, assist=assist),
        _markup(state, current_epoch, settings, research, assist),
    )


async def _handle_assist(
    sessionmaker,
    bot: Bot,
    clock: Clock,
    settings: Settings,
    client_factory: Callable[[Settings], VaultClient],
    *,
    kind: str,
    callback_id: str,
    chat_id: int,
    message_id: int,
    gap_id: int,
    epoch: str,
) -> None:
    """«N · применить» (`kind` link) or «N · набросать» (note), L6a:
    app/core/lens_assist.py's `request`, one transaction -- the switches
    (and, for a link, vaultd's VAULT_LENS_LINKS), today's quota, the
    budget, then a queued draft for the open gap this message carries and
    its job. A refusal rolls both back and says why; nothing is written
    to the vault here. The line or the note comes as its own card once
    the job has made it (`send_assist_results`), and the item reads «—
    пишу строку связи…» / «— набрасываю заметку…» meanwhile."""
    async with sessionmaker() as session:
        timezone = (await get_state(session)).timezone
        code = await lens_assist.request(
            session, settings, clock, gap_id, epoch=epoch, timezone=timezone, kind=kind,
            message_id=message_id, client=client_factory(settings),
        )
        state, research, assist, current_epoch = await _garden_view(session, message_id)
    note = kind == lens_assist.NOTE
    if code == lens_assist.OK:
        answer = DRAFT_ANSWER if note else APPLY_ANSWER
    else:
        refusals = DRAFT_REFUSALS if note else APPLY_REFUSALS
        answer = refusals.get(code, STALE_ANSWER).format(n=lens_assist.per_day(settings, kind))
    logger.info("lens garden press", extra={"event": ("draft_" if note else "apply_") + code})
    await answer_callback(bot, callback_id, answer)
    if state is None:
        return
    await edit_keyboard(
        bot,
        chat_id,
        message_id,
        render(state, research=research, assist=assist),
        _markup(state, current_epoch, settings, research, assist),
    )


# What a tap on the link card answers and appends, per echo_write outcome.
_LINK_OUTCOMES = {
    echo_write.OK: (WRITTEN_ANSWER, LINK_WRITTEN),
    echo_write.EXISTS: (EXISTS_ANSWER, LINK_EXISTS),
    echo_write.CHANGED_SINCE: (CHANGED_ANSWER, LINK_CHANGED),
    echo_write.REFUSED: (LINK_REFUSED_ANSWER, LINK_REFUSED),
    echo_write.BRIDGES_FULL: (BRIDGES_FULL_ANSWER, LINK_BRIDGES_FULL),
    echo_write.DECLINED: (DISMISSED_ANSWER, LINK_DECLINED),
    echo_write.ADOPTED_BEFORE: (WRITTEN_ANSWER, LINK_WRITTEN),
    echo_write.UNAVAILABLE: (UNAVAILABLE_ANSWER, None),
    echo_write.OFF: (OFF_ANSWER, None),
}
# The same on the drafted note's card.
_NOTE_OUTCOMES = {
    echo_write.OK: (ADOPTED_ANSWER, RESULT_ADOPTED),
    echo_write.CHANGED_SINCE: ("Заметки линзы меняли после чтения.", DRAFT_CHANGED),
    echo_write.REFUSED: (REFUSED_ANSWER, LINK_REFUSED),
    echo_write.DECLINED: (DISMISSED_ANSWER, RESULT_DECLINED),
    echo_write.ADOPTED_BEFORE: (ADOPTED_ANSWER, RESULT_ADOPTED),
    echo_write.UNAVAILABLE: (UNAVAILABLE_ANSWER, None),
    echo_write.OFF: (OFF_ANSWER, None),
}


async def _handle_draft_card(
    sessionmaker,
    bot: Bot,
    clock: Clock,
    settings: Settings,
    client_factory: Callable[[Settings], VaultClient],
    *,
    action: str,
    callback_id: str,
    chat_id: int,
    message_id: int,
    gap_id: int,
    epoch: str,
    message_text: str | None,
) -> None:
    """The confirm or decline on a draft's card (L6a): «Да, записать» /
    «Нет» on a link card, «в Inbox» / «не нужно» on a drafted note.

    The confirm is app/core/echo_write.py's `write_gap_draft`: the
    sentence goes into both lens notes through vaultd (at the end of
    the text, or under «Мостики»), or the note
    into the inbox, under one Echo changeset that `/lens undo` takes
    back, and the gap moves to done. The decline is `decline_gap_draft`
    (after settling a write whose answer was lost: written after all
    reads as written). Every definite outcome -- written, already linked,
    a note changed since Echo read it, refused, declined -- edits this
    card with it and removes its keyboard, and re-renders the garden
    message. A vault that did not answer keeps the card as it is: the
    next confirm replays the same changeset; so does a confirm while the
    draft's kind is switched off (`echo_write.OFF`: nothing written, the
    draft kept for when it is on again). A stale tap drops the dead
    keyboard only."""
    client = client_factory(settings)
    async with sessionmaker() as session:
        kind = (await lens.assist_states(session)).get(gap_id, (None, None))[0]
        if action == WRITE:
            outcome = await echo_write.write_gap_draft(
                session, client, clock, settings=settings, gap_id=gap_id, epoch=epoch,
                message_id=message_id,
            )
        else:
            outcome = await echo_write.decline_gap_draft(
                session, client, clock, gap_id=gap_id, epoch=epoch, message_id=message_id
            )
    outcomes = _NOTE_OUTCOMES if kind == lens_assist.NOTE else _LINK_OUTCOMES
    answer, line = outcomes.get(outcome, (STALE_ANSWER, None))
    logger.info("lens garden press", extra={"event": f"{action}_{kind or 'none'}_{outcome}"})
    await answer_callback(bot, callback_id, answer)
    if outcome not in outcomes:
        await _drop_keyboard(bot, chat_id, message_id)
        await _refresh_garden(sessionmaker, bot, settings, gap_id)
        return
    if line is None:
        return
    base = message_text or (DRAFT_HEADER if kind == lens_assist.NOTE else LINK_HEADER)
    await edit_keyboard(bot, chat_id, message_id, with_outcome(base, line), None)
    await _refresh_garden(sessionmaker, bot, settings, gap_id)


async def _result_base(sessionmaker, gap_id: int, message_text: str | None) -> str:
    """The result message's text to edit: as Telegram handed it back, or,
    when it did not (an inaccessible message), the header and the gap
    line."""
    if message_text:
        return message_text
    async with sessionmaker() as session:
        gap = (await lens.research_gaps(session, [gap_id])).get(gap_id)
    if gap is None:
        return RESULT_HEADER
    return "\n".join((RESULT_HEADER, _gap_line(gap.kind, gap.titles, gap.title, 60)))


async def _handle_result(
    sessionmaker,
    bot: Bot,
    clock: Clock,
    settings: Settings,
    client_factory: Callable[[Settings], VaultClient],
    *,
    action: str,
    callback_id: str,
    chat_id: int,
    message_id: int,
    gap_id: int,
    epoch: str,
    message_text: str | None,
) -> None:
    """«в Inbox» or «не нужно» on a research's result message.

    «в Inbox» is app/core/echo_write.py's `adopt_research`: one knowledge
    note in vaultd's inbox holding every visible card, the cards adopted
    and the gap moved to done. «не нужно» rejects the cards and sends
    the gap back to open (never to be researched again). Either one, or
    finding no card left (expired), edits this same message with the
    outcome and removes its keyboard, and re-renders the garden message.
    A stale tap (a wrong epoch, the gap no longer researched, or not this
    message's) answers «Устарело» and removes the dead keyboard, leaving
    the text as it is (the callback's copy may predate an earlier tap's
    outcome line). A refusal («Не получилось записать в Inbox.») or a
    vault that did not answer keeps the message and its buttons as they
    are: nothing was confirmed, and a second «в Inbox» replays the same
    changeset. «не нужно» after such a lost answer first asks vaultd
    (`echo_write.settle_open`): a note that was written after all makes
    the outcome «записано в Inbox» (so `/lens undo` can take it back),
    and a vault that does not answer keeps the buttons."""
    now = clock.now_utc()
    if action == ADOPT:
        client = client_factory(settings)
        async with sessionmaker() as session:
            outcome = await echo_write.adopt_research(
                session, client, clock, gap_id=gap_id, epoch=epoch, message_id=message_id
            )
            if outcome == echo_write.EMPTY:
                # Every card expired (or was hidden): nothing to write, so
                # the gap is back to open, as for a research that found
                # nothing.
                await lens.reopen_researched(session, gap_id)
                await session.commit()
        answers = {
            echo_write.OK: (ADOPTED_ANSWER, RESULT_ADOPTED),
            echo_write.EMPTY: (EMPTY_ANSWER, RESULT_EMPTY),
            echo_write.REFUSED: (REFUSED_ANSWER, None),
            echo_write.UNAVAILABLE: (UNAVAILABLE_ANSWER, None),
        }
        answer, line = answers.get(outcome, (STALE_ANSWER, None))
        closed = outcome in (echo_write.OK, echo_write.EMPTY)
        stale = outcome not in answers
    else:
        settled = None
        async with sessionmaker() as session:
            target = await lens.research_target(session, gap_id, epoch, message_id=message_id)
            row = await echo_write.open_row(session, gap_id) if target is not None else None
            if row is not None:
                # An earlier «в Inbox» whose answer was lost: vaultd may
                # hold the note, so it is settled before the gap moves.
                settled = await echo_write.settle_open(
                    session, client_factory(settings), clock, row
                )
            if target is not None and settled in (None, echo_write.NOTHING):
                await jobs.reject_lens_cards(session, gap_id, now)
                await lens.reopen_researched(session, gap_id)
                await session.commit()
        if target is None:
            outcome, answer, line = "stale", STALE_ANSWER, None
        elif settled == echo_write.UNAVAILABLE:
            outcome, answer, line = echo_write.UNAVAILABLE, UNAVAILABLE_ANSWER, None
        elif settled == echo_write.OK:
            # The note is in the inbox after all; /lens undo takes it back.
            outcome, answer, line = "adopted_before", ADOPTED_ANSWER, RESULT_ADOPTED
        else:
            outcome, answer, line = "declined", DISMISSED_ANSWER, RESULT_DECLINED
        closed, stale = line is not None, target is None
    logger.info("lens research press", extra={"event": outcome})
    await answer_callback(bot, callback_id, answer)
    if stale:
        # Only the dead keyboard goes: the text is left alone. The
        # callback's copy of it may predate an earlier tap's outcome
        # line (a double tap, a crash replay), and writing it back
        # would erase that line.
        await _drop_keyboard(bot, chat_id, message_id)
        return
    if not closed:
        return
    base = await _result_base(sessionmaker, gap_id, message_text)
    await edit_keyboard(bot, chat_id, message_id, with_outcome(base, line), None)
    await _refresh_garden(sessionmaker, bot, settings, gap_id)


async def _drop_keyboard(bot: Bot, chat_id: int, message_id: int) -> None:
    """Remove a message's keyboard and nothing else; an already bare one
    ("message is not modified") is the no-op it should be, as in
    `edit_keyboard`."""
    try:
        await bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=None
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
