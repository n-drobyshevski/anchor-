"""/lens: the lens's status, and Claude Code's switch (anchor-lens-plan.md section 11).

L1 has two commands:

- `/lens` shows whether the lens is on (LENS_ENABLED), how many notes it
  holds (people and concepts), a warning when there are more than
  LENS_CATALOG_MAX_NOTES (the selector, from L2, will not use an
  oversized lens at all rather than drop notes silently), whether
  Claude Code may log in as `anchor_lens`, and how many times the
  `lens` functions were read today. L2 adds when the newest lens round
  ran (the weekly review's self-selection, app/core/lens_review.py) and
  how it ended -- the outcome, never the selector's `why` or a title.
  L3 adds the lens garden (app/tg/garden.py): «Сад: <дата>, открыто N»,
  the newest run's local date and the open gaps across all runs.
  L5 splits the round line by consumer: «Последний разбор» is the
  newest review round only, and «Последняя рефлексия с линзой: <дата>,
  <исход>» the newest idle reflect round (app/core/idle/reflect_lens.py),
  shown once one exists -- so a daily reflect never hides the weekly
  review's line.
- `/lens code on|off` flips the role's LOGIN. Off also ends the
  sessions already open. When the bot's database user may not alter
  the role, or the role does not exist, the reply says so and points
  at docs/claude-access.md: the user does it by hand, once.

L4 (the L4 spec section 5, with the owner's amendments) adds:

- `/lens undo`: Echo's newest inbox write -- the note «в Inbox» made
  from a research's result -- under 14 days old, taken back through
  app/core/echo_write.py's `undo_last` (vaultd's writer-scoped undo:
  it never touches a Claude write). One reply per outcome: undone,
  nothing to undo, expired (vaultd no longer has it), changed (the note
  was edited since, and compare-and-swap refused), refused, or the vault
  did not answer. It works with every switch off: it only ever removes
  what Echo wrote. Since L6a the newest write may also be a link line
  «применить» put into two lens notes; its replies say so, and a line
  taken back from one note only (the other was edited since) is
  «отменено частично». A note «набросать» drafted is an inbox note like
  a research's, and reads as one.
- `/lens research now`: run the lens research a tap on «исследовать»
  queued, without waiting for an idle slot (the same idea as
  `/lens garden now`, through `manual_lens_research_gate`).
- a status line for lens research in flight: «Исследования: идёт N,
  ждут решения M» (counts from app/research/jobs.py's
  `lens_job_outcomes`).

Telegram only, like /claude: opening a database door is an access
decision, and a web session must not be able to make it
(app/web/ingress.py's BLOCKED_COMMANDS, and the router's is_web_sink
guard). The same holds for `/lens undo`, a write to the vault.

Counts only. This module never reads a title, a body or a card: it asks
app/vault/lens.py and app/research/jobs.py for numbers and a switch's
state, and app/core/echo_write.py for an outcome code.
"""

from __future__ import annotations

import datetime

from app.config import Settings
from app.core import clock as clock_module
from app.core import echo_write
from app.core.clock import Clock
from app.core.idle import gate as idle_gate
from app.core.idle.planner import plan_manual_garden, plan_manual_lens_research
from app.core.state import get_state
from app.llm import claude_sub
from app.research import jobs
from app.tg import research as research_ui
from app.tg.vault import _ru_plural
from app.vault import lens
from app.vault.client import VaultClient

ON_LINE = "Линза: включена."
OFF_LINE = "Линза: выключена (LENS_ENABLED). Заметки линзы индексируются как знания, но целиком не хранятся."
COUNTS_LINE = "Заметок в линзе: {total} — людей {people} · понятий {concepts}."
OVER_LIMIT_LINE = (
    "Больше {limit} заметок (LENS_CATALOG_MAX_NOTES): Echo не будет опираться на линзу, "
    "пока их не станет меньше."
)
CODE_ON_LINE = "Claude Code: доступ к линзе открыт (роль anchor_lens может войти)."
CODE_OFF_LINE = "Claude Code: доступ к линзе закрыт."
CODE_MISSING_LINE = "Claude Code: роли anchor_lens нет — см. docs/claude-access.md."
READS_LINE = "Чтений сегодня: {n}."
# L2: the newest `lens_round`, in the user's local date; one outcome
# phrase per ck_lens_round_outcome value (app/vault/lens.py's ROUND_OUTCOMES).
LAST_ROUND_LINE = "Последний разбор: {date}, {outcome}."
# L5: the newest `reflect` round, the same way; its outcomes speak of
# Echo's notes, not of the review's proposals.
LAST_REFLECT_LINE = "Последняя рефлексия с линзой: {date}, {outcome}."
# L3: the newest garden run, in the user's local date, and the gaps
# still open across all runs (app/vault/lens.py's `garden_status`).
GARDEN_LINE = "Сад: {date}, открыто {n}."
ROUND_OUTCOME_TEXT = {
    "grounded": "предложения опираются на линзу",
    "empty": "подходящих заметок не нашлось",
    "fallback": "линза не сработала, предложения без неё",
}
REFLECT_OUTCOME_TEXT = {
    "grounded": "заметки опираются на линзу",
    "empty": "подходящих заметок не нашлось",
    "fallback": "линза не сработала, заметки без неё",
}
UNRECORDED_LINE = (
    "Чтений без записи: {n} — транзакция чтения была откачена (или база упала и сбила "
    "счётчик). Такое чтение могло вернуть заметки; см. docs/claude-access.md."
)
# L4: lens research in flight -- running, and finished with cards still
# waiting for «в Inbox» or «не нужно».
RESEARCH_LINE = "Исследования: идёт {running}, ждут решения {ready}."
USAGE = (
    "/lens — состояние линзы\n"
    "/lens code on — открыть Claude Code доступ к линзе (только к ней)\n"
    "/lens code off — закрыть доступ и оборвать открытые сессии\n"
    "/lens undo — отменить последнюю запись Echo (Inbox или строку связи; до 14 дней)\n"
    "/lens garden now — запустить сад сейчас, не дожидаясь фонового окна\n"
    "/lens research now — запустить заказанное исследование сейчас, не дожидаясь фонового окна"
)

# `/lens garden now`: one reply per app/core/idle/gate.py's
# `manual_garden_gate` reason. The garden's own message then follows
# from app/tg/garden.py, under its usual holds.
GARDEN_NOW_STARTED = (
    "Сад запущен. Итог придёт отдельным сообщением, когда он закончит "
    "(в тихие часы — после них)."
)
GARDEN_NOW_REPLIES = {
    idle_gate.DISABLED: "Фоновые задачи выключены (IDLE_ENABLED).",
    idle_gate.PAUSED: "Echo на паузе — сад подождёт.",
    idle_gate.WELFARE_COOLDOWN: "Сейчас не время для сада. Попробуй завтра.",
    idle_gate.BUSY: "Сейчас идёт другая фоновая задача. Попробуй через пару минут.",
    idle_gate.MAX_JOBS: "На сегодня лимит фоновых задач исчерпан.",
    idle_gate.IDLE_CAP: "На сегодня бюджет фоновых задач исчерпан.",
    idle_gate.RESERVE: "На сегодня бюджет исчерпан.",
    idle_gate.GARDEN_OFF: "Сад выключен (LENS_ENABLED, LENS_GARDEN_ENABLED, заметки из хранилища).",
    idle_gate.LENS_SIZE: "Для сада в линзе нужно от 3 заметок (и не больше лимита каталога).",
    idle_gate.NOT_DUE: "Сад на этой неделе уже был. Следующий — на новой неделе.",
    # The garden's role runs on the Claude subscription, which is at its
    # limit; `garden_now` says until when (GARDEN_NOW_SUB_BUSY) when the
    # guard still says so, and this line when it no longer does.
    idle_gate.SUB_BUSY: "Подписка Claude на лимите — сад подождёт. Попробуй позже.",
}
GARDEN_NOW_SUB_BUSY = "Подписка Claude на лимите до {time} — сад можно будет запустить тогда."
# A reason neither table words (a race on the run's key, "dedup", or a
# gate reason added later): said with its code (app/tg/research.py's
# `fallback`), so the owner can report it.
GARDEN_NOW_FAILED = "Не вышло запустить сад: {error}. Попробуй ещё раз."

# `/lens research now`: one reply per `manual_lens_research_gate` reason.
# The result message then follows from app/tg/garden.py, under its holds.
RESEARCH_NOW_STARTED = (
    "Исследование запущено. Итог придёт отдельным сообщением, когда оно "
    "закончит (в тихие часы — после них)."
)
RESEARCH_NOW_REPLIES = {
    idle_gate.DISABLED: GARDEN_NOW_REPLIES[idle_gate.DISABLED],
    idle_gate.PAUSED: "Echo на паузе — исследование подождёт.",
    idle_gate.WELFARE_COOLDOWN: "Сейчас не время для исследования. Попробуй завтра.",
    idle_gate.BUSY: GARDEN_NOW_REPLIES[idle_gate.BUSY],
    idle_gate.MAX_JOBS: GARDEN_NOW_REPLIES[idle_gate.MAX_JOBS],
    idle_gate.IDLE_CAP: GARDEN_NOW_REPLIES[idle_gate.IDLE_CAP],
    idle_gate.RESERVE: GARDEN_NOW_REPLIES[idle_gate.RESERVE],
    idle_gate.LENS_RESEARCH_OFF: "Исследования выключены.",
    idle_gate.EMPTY_LENS_PACKET: "Исследования выключены: в PACKET_LENS нет сайтов.",
    idle_gate.NO_LENS_JOB: "Нечего запускать: сначала нажми «исследовать» под пунктом сада.",
    idle_gate.SUB_BUSY: "Подписка Claude на лимите — исследование подождёт. Попробуй позже.",
}
RESEARCH_NOW_SUB_BUSY = (
    "Подписка Claude на лимите до {time} — исследование можно будет запустить тогда."
)
RESEARCH_NOW_FAILED = "Не вышло запустить исследование: {error}. Попробуй ещё раз."

# L4: `/lens undo`, one reply per echo_write.undo_last outcome.
UNDO_REPLIES = {
    echo_write.UNDONE: "Отменено: последняя заметка Echo в Inbox удалена.",
    echo_write.NOTHING: (
        "Нечего отменять: за 14 дней нет записей Echo (в Inbox или строк связи), "
        "которые ещё можно отменить."
    ),
    echo_write.EXPIRED: (
        "Эту запись уже не отменить: хранилище её больше не помнит. "
        "Если заметка не нужна, удали её в Obsidian."
    ),
    echo_write.CHANGED: (
        "Не отменено: заметку меняли после записи, и я её не трогаю, чтобы не потерять "
        "правки. Если она не нужна, удали её в Obsidian."
    ),
    echo_write.REFUSED: "Хранилище отказало в отмене (например, лимит отмен в час). Попробуй позже.",
    echo_write.UNAVAILABLE: "Хранилище не ответило. Попробуй ещё раз позже.",
}
# L6a: the same for a link line «применить» wrote into two lens notes
# (purpose `link`); an outcome not here reads as above.
UNDO_LINK_REPLIES = {
    echo_write.UNDONE: "Отменено: строка связи убрана из обеих заметок.",
    echo_write.PARTIAL: (
        "Отменено частично: одну заметку меняли после записи — там строка осталась."
    ),
    echo_write.CHANGED: "Обе заметки меняли после записи — убери строку сам.",
}


def undo_reply(outcome: str, purpose: str | None) -> str:
    """The `/lens undo` reply for `echo_write.undo_last`'s answer."""
    if purpose == echo_write.PURPOSE_LINK and outcome in UNDO_LINK_REPLIES:
        return UNDO_LINK_REPLIES[outcome]
    if outcome == echo_write.PARTIAL:
        return UNDO_REPLIES[echo_write.UNDONE]
    return UNDO_REPLIES.get(outcome, UNDO_REPLIES[echo_write.UNAVAILABLE])

# L3: lens.gaps() joins the doors. Its proposals were written from the
# lens alone, so they are no more than lens.notes() already shows; the
# reply says so, and that a gap closed by the recheck reads «closed».
CODE_SET_ON = (
    "Доступ открыт: Claude Code может читать линзу через lens.notes(), lens.graph(), "
    "lens.rounds() и lens.gaps(). lens.rounds() отдаёт, какие заметки выбрали еженедельный "
    "разбор и рефлексия, но не объяснение почему: у разбора оно написано по твоей неделе и "
    "видно только тебе, у рефлексии не хранится вовсе. "
    "lens.gaps() — предложения сада линзы, написанные только по самой линзе, и их статус "
    "(открыто, сделано, не нужно или закрыто). Больше ничего из заметок. Каждое чтение "
    "считается. Закрыть: /lens code off"
)
CODE_SET_OFF = "Доступ закрыт."
CODE_SET_OFF_TERMINATED = "Доступ закрыт, оборвано сессий: {n}."
CODE_SET_OFF_TERMINATE_FAILED = (
    "Вход закрыт, но открытые сессии оборвать не вышло: не хватает прав. Они закончатся "
    "сами при отключении; сразу — вручную, см. docs/claude-access.md."
)
CODE_MISSING = (
    "Роли anchor_lens нет в базе: миграция не смогла её создать. Создай её вручную — "
    "см. docs/claude-access.md."
)
CODE_ERROR = (
    "Не вышло изменить доступ: ошибка базы. Попробуй ещё раз; вручную — "
    "ALTER ROLE anchor_lens {word}, см. docs/claude-access.md."
)
CODE_DENIED = (
    "Не хватает прав: пользователь базы бота не может менять роль anchor_lens. "
    "Сделай это вручную (ALTER ROLE anchor_lens {word}) — см. docs/claude-access.md."
)

# «Claude Code прочитал линзу: N раз» -- the daily Claude digest's line
# (app/tg/claude.py's run_library_digest).
DIGEST_LINE = "Claude Code прочитал линзу: {n} {noun}."
DIGEST_FORMS = ("раз", "раза", "раз")
DIGEST_UNRECORDED_LINE = "Ещё чтений линзы без записи (транзакция откачена): {n}."


def _day_bounds(day: datetime.date, timezone: str) -> tuple[datetime.datetime, datetime.datetime]:
    start = clock_module.combine_local(day, datetime.time(0, 0), timezone)
    end = clock_module.combine_local(day + datetime.timedelta(days=1), datetime.time(0, 0), timezone)
    return start, end


async def status(sessionmaker, settings: Settings, clock: Clock) -> str:
    async with sessionmaker() as session:
        timezone = (await get_state(session)).timezone
        per_kind = await lens.counts(session)
        can_login = await lens.code_access(session)
        start, end = _day_bounds(clock_module.local_date(clock, timezone), timezone)
        reads = await lens.reads_between(session, start, end)
        unrecorded = await lens.unrecorded_reads(session)
        last = await lens.last_round(session, consumer="review")
        last_reflect = await lens.last_round(session, consumer="reflect")
        garden = await lens.garden_status(session)
        outcomes = await jobs.lens_job_outcomes(session)
        # «ждут решения» counts only results the user can act on: the
        # gap still researched and its result message sent. A result
        # waiting out a hold, or one whose gap a recheck resolved, has
        # no live buttons.
        ready_ids = [gap_id for gap_id, outcome in outcomes.items() if outcome == jobs.READY]
        live = await lens.research_gaps(session, ready_ids)
    running = list(outcomes.values()).count(jobs.RUNNING)
    ready = sum(
        1
        for gap in live.values()
        if gap.status == "researched" and gap.research_message_id is not None
    )
    people, concepts = per_kind.get("person", 0), per_kind.get("concept", 0)
    lines = [
        ON_LINE if settings.LENS_ENABLED else OFF_LINE,
        COUNTS_LINE.format(total=people + concepts, people=people, concepts=concepts),
    ]
    if people + concepts > settings.LENS_CATALOG_MAX_NOTES:
        lines.append(OVER_LIMIT_LINE.format(limit=settings.LENS_CATALOG_MAX_NOTES))
    if can_login is None:
        lines.append(CODE_MISSING_LINE)
    else:
        lines.append(CODE_ON_LINE if can_login else CODE_OFF_LINE)
    lines.append(READS_LINE.format(n=reads))
    if last is not None:
        lines.append(
            LAST_ROUND_LINE.format(
                date=clock_module.local_date_of(last.created_at, timezone).strftime("%d.%m.%Y"),
                outcome=ROUND_OUTCOME_TEXT.get(last.outcome, last.outcome),
            )
        )
    if last_reflect is not None:
        lines.append(
            LAST_REFLECT_LINE.format(
                date=clock_module.local_date_of(last_reflect.created_at, timezone).strftime("%d.%m.%Y"),
                outcome=REFLECT_OUTCOME_TEXT.get(last_reflect.outcome, last_reflect.outcome),
            )
        )
    if garden is not None:
        lines.append(
            GARDEN_LINE.format(
                date=clock_module.local_date_of(garden.last_run_at, timezone).strftime("%d.%m.%Y"),
                n=garden.open,
            )
        )
    if running or ready:
        lines.append(RESEARCH_LINE.format(running=running, ready=ready))
    if unrecorded:
        lines.append(UNRECORDED_LINE.format(n=unrecorded))
    return "\n".join(lines)


async def menu_counts(sessionmaker, clock: Clock) -> tuple[int, bool | None, int]:
    """What /menu's «🔭 Линза» card shows (menu redesign): the notes in
    the lens, whether Claude Code may log in (None: the role is
    missing), and today's lens reads -- the first three numbers of
    `status` above, from the same calls. Counts only, like the rest of
    this module."""
    async with sessionmaker() as session:
        timezone = (await get_state(session)).timezone
        per_kind = await lens.counts(session)
        can_login = await lens.code_access(session)
        start, end = _day_bounds(clock_module.local_date(clock, timezone), timezone)
        reads = await lens.reads_between(session, start, end)
    notes = per_kind.get("person", 0) + per_kind.get("concept", 0)
    return notes, can_login, reads


async def code(sessionmaker, on: bool) -> str:
    async with sessionmaker() as session:
        outcome = await lens.set_code_access(session, on)
    if outcome.state == "missing":
        return CODE_MISSING
    if outcome.state == "denied":
        return CODE_DENIED.format(word="LOGIN" if on else "NOLOGIN")
    if outcome.state == "error":
        return CODE_ERROR.format(word="LOGIN" if on else "NOLOGIN")
    if on:
        return CODE_SET_ON
    if outcome.terminate_failed:
        return CODE_SET_OFF_TERMINATE_FAILED
    if outcome.terminated:
        return CODE_SET_OFF_TERMINATED.format(n=outcome.terminated)
    return CODE_SET_OFF


async def undo(sessionmaker, settings: Settings, clock: Clock, client_factory) -> str:
    """`/lens undo` (module docstring). No switch gates it: it only ever
    removes a note Echo wrote, and vaultd refuses anything else."""
    client = client_factory(settings)
    async with sessionmaker() as session:
        outcome, purpose = await echo_write.undo_last(session, client, clock)
    return undo_reply(outcome, purpose)


async def command(
    sessionmaker,
    settings: Settings,
    clock: Clock,
    args: str | None,
    client_factory=VaultClient.from_settings,
) -> str:
    words = (args or "").split()
    if not words:
        return await status(sessionmaker, settings, clock)
    if words == ["code", "on"]:
        return await code(sessionmaker, True)
    if words == ["code", "off"]:
        return await code(sessionmaker, False)
    if words == ["undo"]:
        return await undo(sessionmaker, settings, clock, client_factory)
    if words == ["garden", "now"]:
        return await garden_now(sessionmaker, settings, clock)
    if words == ["research", "now"]:
        return await research_now(sessionmaker, settings, clock)
    return USAGE


async def garden_now(sessionmaker, settings: Settings, clock: Clock) -> str:
    """`/lens garden now`: queue one garden pass outside the idle
    schedule (app/core/idle/planner.py's `plan_manual_garden`). It keeps
    the pause, the welfare cooldown, every budget row and once per ISO
    week; it skips only the waits that keep idle work out of the user's
    way, since the user asked."""
    async with sessionmaker() as session:
        run_id, reason = await plan_manual_garden(session, settings, clock)
    if run_id is not None:
        return GARDEN_NOW_STARTED
    if reason == idle_gate.SUB_BUSY:
        return await _sub_busy_reply(
            sessionmaker, settings, clock, GARDEN_NOW_SUB_BUSY, GARDEN_NOW_REPLIES[reason]
        )
    return GARDEN_NOW_REPLIES.get(reason) or GARDEN_NOW_FAILED.format(
        error=research_ui.fallback(reason)
    )


async def research_now(sessionmaker, settings: Settings, clock: Clock) -> str:
    """`/lens research now`: run the lens research a tap on «исследовать»
    queued, without the idle wait (app/core/idle/planner.py's
    `plan_manual_lens_research`). It takes no quota of its own (the
    /study quota went at the tap), and every budget row still holds."""
    async with sessionmaker() as session:
        run_id, reason = await plan_manual_lens_research(session, settings, clock)
    if run_id is not None:
        return RESEARCH_NOW_STARTED
    if reason == idle_gate.SUB_BUSY:
        return await _sub_busy_reply(
            sessionmaker, settings, clock, RESEARCH_NOW_SUB_BUSY, RESEARCH_NOW_REPLIES[reason]
        )
    return RESEARCH_NOW_REPLIES.get(reason) or RESEARCH_NOW_FAILED.format(
        error=research_ui.fallback(reason)
    )


async def _sub_busy_reply(
    sessionmaker, settings: Settings, clock: Clock, template: str, untimed: str
) -> str:
    """The `sub_busy` reply with the time the subscription's guard
    (app/llm/claude_sub.py's `busy_now`) gives, in the owner's time and
    with the date when it is not today; `untimed` if it no longer says
    busy."""
    async with sessionmaker() as session:
        until = await claude_sub.busy_now(session, settings, clock)
        timezone = (await get_state(session)).timezone
    if until is None:
        return untimed
    local = clock_module.to_local(until, timezone)
    today = clock_module.local_date(clock, timezone)
    return template.format(time=local.strftime("%H:%M" if local.date() == today else "%d.%m %H:%M"))


async def digest_line(session, start: datetime.datetime, end: datetime.datetime) -> str | None:
    """The daily Claude digest's lens line for [start, end), or None when
    Claude Code read nothing in it. A count, never what was read -- plus
    any read whose record was rolled back before a recorded one in the
    window (app/vault/lens.py's `unrecorded_between`)."""
    n = await lens.reads_between(session, start, end)
    hidden = await lens.unrecorded_between(session, start, end)
    lines = []
    if n:
        lines.append(DIGEST_LINE.format(n=n, noun=_ru_plural(n, DIGEST_FORMS)))
    if hidden:
        lines.append(DIGEST_UNRECORDED_LINE.format(n=hidden))
    return " ".join(lines) or None
