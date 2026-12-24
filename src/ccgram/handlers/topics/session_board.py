"""The pinned list of running sessions (``CCGRAM_SESSION_BOARD``).

One message in the chat's General lane lists every agent session the
multiplexer reports, one button per session::

    15 sessions · 1 needs you · 4 working · 2 finished

    > web/api needs you 3 minutes ago
    > store/support finished 20 minutes ago

    [• All] [Active] [Finished] [Idle]
    [✋ web/api · claude · Fix the login redirect ]   red
    [⏳🧵 store/admin · codex · Label the trades   ]   blue
    [‹] [1/2 ↻] [›]

The text holds what changed: its first line is all the pinned bar shows, and
below it the sessions waiting for the user or finished since they last looked.
Telegram keeps the relative times current by itself, so they cost no edits.
Everything about one session is on its button, in the color of its state.

A session that has a topic is a plain link to it, so pressing it can only jump
there. Any other session opens its topic through the same path as an accepted
offer (``topic_announce.open_topic_from_announcement``), which refuses a second
topic for one session.

Keeping the message on screen takes three mechanisms, because Telegram tells a
bot nothing about a deleted message:

  - an edit answered with "message to edit not found" posts a new board. A
    minute without changes repeats the last edit just to ask. This sees a
    message deleted in Telegram Desktop, which deletes it for the bot as well;
  - Telegram for Android deletes a bot's message for the user only, and the bot
    keeps editing a message nobody sees. So a new session posts the board again
    instead of editing it;
  - ``/board`` posts it on demand.

Telegram marks every pin with a service line of its own; ``drop_pin_notice``
deletes the ones about the board.

The poll loop drives the refresh with the confirmed complete listing. State
(message id, page, sessions already shown) persists to ``session_board.json``.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from telegram import InlineKeyboardButton as Button
from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest, RetryAfter, TelegramError

from ... import window_query
from ...config import config
from ...multiplexer import multiplexer as tmux_manager
from ...multiplexer.base import canonical_window_id
from ...providers import get_provider_for_window
from ...telegram_client import PTBTelegramClient, TelegramClient
from ...telegram_rate_limiter import NO_RETRY_RATE_LIMIT_ARGS, retry_after_seconds
from ...thread_router import thread_router
from ...utils import atomic_write_json
from ..callback_data import CB_BOARD_OPEN, CB_BOARD_PAGE
from ..callback_registry import register
from ..messaging_pipeline.message_sender import (
    NO_LINK_PREVIEW,
    rate_limit_send_message,
    safe_reply,
)
from .topic_announce import ANNOUNCE_FAILED, open_topic_from_announcement
from .topic_orchestration import collect_target_chats

if TYPE_CHECKING:
    from telegram.ext import ContextTypes

    from ...multiplexer.base import WindowRef

logger = structlog.get_logger()

_STORE_NAME = "session_board.json"

ROWS_PER_PAGE = 10
_MAX_BUTTON = 60
_DIGEST_LENGTH = 16

# Seconds: between looks at the listing, between two edits of one board,
# between two postings of it, and between "is it still there?" edits.
_CHECK_INTERVAL = 3.0
_EDIT_INTERVAL = 15.0
_POST_INTERVAL = 60.0
_VERIFY_INTERVAL = 60.0
# How long a session title is trusted before its files are read again.
_TITLE_TTL = 60.0

_UNKNOWN_ICON = "▫️"
_TOPIC_ICON = "🧵"
_SHORT_AGENT_NAMES = {"antigravity": "agy"}


@dataclass(frozen=True, slots=True)
class _State:
    """How one backend run state reads in the text and on a button."""

    icon: str
    word: str = ""
    color: str = ""


# In the order the text counts them. Idle needs no mention there.
_STATES = {
    "blocked": _State("✋", "needs you", "danger"),
    "working": _State("⏳", "working", "primary"),
    "done": _State("✅", "finished", "success"),
    "idle": _State("💤"),
}
# The states worth a line of text, and how many lines they may take together.
_NEWS_STATES = ("blocked", "done")
_MAX_NEWS = 5

# Filter → its button and the states it shows. "" holds every session.
_VIEWS = {
    "": ("All", None),
    "active": ("Active", {"blocked", "working"}),
    "done": ("Finished", {"done"}),
    "idle": ("Idle", {"idle"}),
}

OUTAGE = "<b>Sessions</b> · the multiplexer is not answering since {since}"
EMPTY = "No agent sessions are running."
BOARD_OFF = "The session board is off. Set CCGRAM_SESSION_BOARD=true to use it."
BOARD_POSTED = "📌 The session board is in the main chat."
SESSION_GONE = "This session has ended"
SESSION_UNNAMED = (
    "This agent has not started a session yet. Send it a first prompt at the "
    "desk, then open it here."
)
OPENING = "🧵 Opening the topic…"
ALREADY_OPEN = "Its topic is already open, tap again to jump there"


@dataclass(slots=True)
class Board:
    """One chat's board message and what it last showed."""

    message_id: int = 0
    page: int = 0
    view: str = ""
    known: set[str] = field(default_factory=set)
    open_topics: frozenset[str] = frozenset()
    shown: tuple[str, InlineKeyboardMarkup] | None = None
    outage: bool = False
    edited_at: float = 0.0
    posted_at: float = 0.0
    blocked_until: float = 0.0


@dataclass(frozen=True, slots=True)
class Row:
    """One session as the board shows it."""

    window_id: str
    name: str
    details: str = ""
    state: str = ""
    link: str = ""
    active_at: int = 0


_boards: dict[int, Board] = {}
# window id → (title, when to read it again)
_titles: dict[str, tuple[str, float]] = {}
_loaded_from: Path | None = None
_saved: dict[str, dict[str, object]] = {}
_next_check = 0.0
_bot_username = ""
_sync_lock = asyncio.Lock()


def reset_for_testing() -> None:
    """Forget every board so a test can point ``config_dir`` elsewhere."""
    global _loaded_from, _saved, _next_check, _bot_username, _sync_lock
    _boards.clear()
    _titles.clear()
    _loaded_from = None
    _saved = {}
    _next_check = 0.0
    _bot_username = ""
    _sync_lock = asyncio.Lock()


# ── State on disk ──────────────────────────────────────────────────────────


def _store_path() -> Path:
    return config.config_dir / _STORE_NAME


def _ensure_loaded() -> None:
    global _loaded_from
    path = _store_path()
    if _loaded_from == path:
        return
    _loaded_from = path
    _boards.clear()
    try:
        raw = json.loads(path.read_text())
        for chat_id, entry in raw.items():
            _boards[int(chat_id)] = Board(
                message_id=int(entry["message_id"]),
                page=int(entry["page"]),
                view=str(entry.get("view", "")),
                known={str(window_id) for window_id in entry["known"]},
            )
    except OSError, ValueError, TypeError, KeyError, AttributeError:
        return


def _persist() -> None:
    """Write the state if it differs from what the file holds."""
    global _saved
    data = {
        str(chat_id): {
            "message_id": board.message_id,
            "page": board.page,
            "view": board.view,
            "known": sorted(board.known),
        }
        for chat_id, board in _boards.items()
        if board.message_id
    }
    if data == _saved:
        return
    try:
        atomic_write_json(_store_path(), data)
        _saved = data
    except OSError:
        logger.warning("Could not persist the session board")


# ── What the board says ────────────────────────────────────────────────────


def window_digest(window_id: str) -> str:
    """A callback-sized name for a window; herdr targets exceed the 64 bytes."""
    canonical = canonical_window_id(window_id)
    return hashlib.sha256(canonical.encode()).hexdigest()[:_DIGEST_LENGTH]


def _is_listed(window: WindowRef) -> bool:
    """Every adoptable session, plus agents that have not named theirs yet.

    What stays out is what the backend refuses for good: ccgram's own window
    and one session shared by several panes.
    """
    unnamed = not window.native_session_id and bool(window.pane_current_command)
    hidden = any(part.startswith("__") for part in session_name(window).split("/"))
    return window.topic_eligible or (
        unnamed and not hidden and tmux_manager.capabilities.native_topic_targets
    )


def session_name(window: WindowRef) -> str:
    """``space/tab``, or the window's own name where there are no spaces."""
    name = window.location or window.window_name.strip()
    if not name or name.isdigit():
        name = f"{Path(window.cwd).name} {name}".strip()
    return name


def _agent_name(window: WindowRef) -> str:
    name = (
        window_query.get_window_provider(window.window_id)
        or window.native_agent
        or window.pane_current_command
    )
    return _SHORT_AGENT_NAMES.get(name, name)


def _read_title(window: WindowRef) -> str:
    """The title the agent itself gave this session. Reads files."""
    view = window_query.view_window(window.window_id)
    session_id = window.native_session_id or (view.session_id if view else "")
    if not session_id:
        return ""
    name = window_query.get_window_provider(window.window_id) or window.native_agent
    provider = get_provider_for_window(window.window_id, provider_name=name or None)
    transcript = str(view.transcript_path) if view and view.transcript_path else ""
    return " ".join(provider.session_title(session_id, transcript).split())


async def _session_titles(windows: Sequence[WindowRef]) -> list[str]:
    """Titles for *windows*, rereading only those not checked for a while."""
    now = time.monotonic()
    live = {window.window_id for window in windows}
    for gone in _titles.keys() - live:
        del _titles[gone]
    stale = [w for w in windows if _titles.get(w.window_id, ("", 0.0))[1] <= now]
    fresh = await asyncio.to_thread(lambda: [_read_title(w) for w in stale])
    for window, title in zip(stale, fresh, strict=True):
        _titles[window.window_id] = (title, now + _TITLE_TTL)
    return [_titles[window.window_id][0] for window in windows]


def _details(window: WindowRef, title: str) -> str:
    """The agent and the title, minus what the name already says."""
    name = session_name(window)
    agent = _agent_name(window)
    # The full topic-label style already starts with the agent's name.
    if name.lower().startswith(agent.lower()):
        agent = ""
    if title in (name, window.window_name.strip()):
        title = ""
    return " · ".join(part for part in (agent, title) if part)


def _last_activity(window: WindowRef) -> int:
    """When the session's transcript last grew, to the minute. 0 if unknown."""
    view = window_query.view_window(window.window_id)
    if view is None or not view.transcript_path:
        return 0
    try:
        return int(os.stat(view.transcript_path).st_mtime) // 60 * 60
    except OSError:
        return 0


async def _topic_link(client: TelegramClient, chat_id: int, thread_id: int) -> str:
    global _bot_username
    if chat_id < 0:
        return f"https://t.me/c/{str(chat_id).removeprefix('-100')}/{thread_id}"
    if not _bot_username:
        _bot_username = (await client.get_me()).username or ""
    return f"https://t.me/{_bot_username}/{thread_id}"


def _open_topics(chat_id: int) -> dict[str, int]:
    """Window id → topic, for the topics of one chat."""
    return {
        canonical_window_id(window_id): thread_id
        for _user, chat, thread_id, window_id in (
            thread_router.iter_thread_bindings_with_chat()
        )
        if chat == chat_id
    }


async def _build_rows(
    client: TelegramClient,
    chat_id: int,
    windows: Sequence[WindowRef],
    threads: dict[str, int],
) -> list[Row]:
    """One row per listed session, in the order the multiplexer shows them."""
    titles = await _session_titles(windows)
    news = [window for window in windows if window.agent_state in _NEWS_STATES]
    times = await asyncio.to_thread(
        lambda: {window.window_id: _last_activity(window) for window in news}
    )
    rows: list[Row] = []
    for window, title in zip(windows, titles, strict=True):
        thread_id = threads.get(canonical_window_id(window.window_id))
        rows.append(
            Row(
                window.window_id,
                session_name(window),
                _details(window, title),
                window.agent_state,
                await _topic_link(client, chat_id, thread_id) if thread_id else "",
                times.get(window.window_id, 0),
            )
        )
    return rows


def _button(text: str, data: str, *, url: str = "", color: str = "") -> Button:
    # ``style`` is newer than the typed arguments of python-telegram-bot 22.6.
    extra = {"style": color} if color else None
    if url:
        return Button(text, url=url, api_kwargs=extra)
    return Button(text, callback_data=data, api_kwargs=extra)


def _row_button(row: Row) -> Button:
    state = _STATES.get(row.state, _State(_UNKNOWN_ICON))
    text = f"{state.icon}{_TOPIC_ICON if row.link else ''} {row.name}"
    if row.details:
        text += f" · {row.details}"
    if len(text) > _MAX_BUTTON:
        text = text[: _MAX_BUTTON - 1].rstrip() + "…"
    data = f"{CB_BOARD_OPEN}{window_digest(row.window_id)}"
    return _button(text, data, url=row.link, color=state.color)


def _time_tag(unix: int, style: str) -> str:
    """A time each client shows in its own zone, with UTC for older ones."""
    fallback = datetime.fromtimestamp(unix, UTC).strftime("%d.%m %H:%M UTC")
    return f'<tg-time unix="{unix}" format="{style}">{fallback}</tg-time>'


def _news_line(row: Row) -> str:
    name = f"<b>{html.escape(row.name)}</b>"
    if row.link:
        name = f'<a href="{row.link}">{name}</a>'
    line = f"{name} {_STATES[row.state].word}"
    return f"{line} {_time_tag(row.active_at, 'r')}" if row.active_at else line


def _render_text(rows: list[Row]) -> str:
    if not rows:
        return EMPTY
    counts = Counter(row.state for row in rows)
    total = f"<b>{len(rows)} session{'' if len(rows) == 1 else 's'}</b>"
    summary = [total] + [
        f"{counts[name]} {state.word}"
        for name, state in _STATES.items()
        if state.word and counts[name]
    ]
    news = [row for row in rows if row.state in _NEWS_STATES]
    news.sort(key=lambda row: (_NEWS_STATES.index(row.state), -row.active_at))
    header = " · ".join(summary)
    if not news:
        return header
    lines = "\n".join(_news_line(row) for row in news[:_MAX_NEWS])
    return f"{header}\n\n<blockquote>{lines}</blockquote>"


def _view_buttons(rows: list[Row], view: str) -> list[Button]:
    """The filters that would show something, or none if one shows it all."""
    states = {row.state for row in rows}
    offered = [
        (key, label)
        for key, (label, wanted) in _VIEWS.items()
        if wanted is None or states & wanted
    ]
    if len(offered) <= 2:  # noqa: PLR2004 — "All" and one filter equal to it
        return []
    return [
        _button(f"• {label}" if key == view else label, f"{CB_BOARD_PAGE}{key}:0")
        for key, label in offered
    ]


def render_board(
    rows: list[Row], view: str, page: int
) -> tuple[str, InlineKeyboardMarkup, str, int]:
    """Return the text, the buttons, and the filter and page actually shown."""
    view = view if view in _VIEWS else ""
    wanted = _VIEWS[view][1]
    listed = [row for row in rows if wanted is None or row.state in wanted]
    if not listed:
        # Nothing is in that state any more: a blank board would look broken.
        view, listed = "", rows
    pages = max(1, -(-len(listed) // ROWS_PER_PAGE))
    page = min(max(page, 0), pages - 1)

    def turn(text: str, to: int) -> Button:
        return _button(text, f"{CB_BOARD_PAGE}{view}:{to}")

    navigation = [turn(f"{page + 1}/{pages} ↻" if pages > 1 else "↻ Refresh", page)]
    if page > 0:
        navigation.insert(0, turn("‹", page - 1))
    if page < pages - 1:
        navigation.append(turn("›", page + 1))
    start = page * ROWS_PER_PAGE
    keyboard = [
        _view_buttons(rows, view),
        *([_row_button(row)] for row in listed[start : start + ROWS_PER_PAGE]),
        navigation,
    ]
    markup = InlineKeyboardMarkup([line for line in keyboard if line])
    return _render_text(rows), markup, view, page


# ── Keeping the message on screen ──────────────────────────────────────────


async def _edit(
    client: TelegramClient,
    chat_id: int,
    message_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup,
) -> bool:
    """Edit the board, returning False once the message no longer exists."""
    try:
        await client.edit_message_text(
            text,
            chat_id=chat_id,
            message_id=message_id,
            parse_mode="HTML",
            link_preview_options=NO_LINK_PREVIEW,
            reply_markup=keyboard,
            rate_limit_args=NO_RETRY_RATE_LIMIT_ARGS,
        )
    except BadRequest as exc:
        reason = exc.message.lower()
        if "not modified" in reason:
            return True
        if "not found" in reason or "can't be edited" in reason:
            return False
        raise
    return True


async def _post(
    client: TelegramClient, chat_id: int, text: str, keyboard: InlineKeyboardMarkup
) -> int:
    """Send the board to General and pin it, returning the message id."""
    message = await client.send_message(
        chat_id,
        text,
        parse_mode="HTML",
        link_preview_options=NO_LINK_PREVIEW,
        reply_markup=keyboard,
        disable_notification=True,
        rate_limit_args=NO_RETRY_RATE_LIMIT_ARGS,
    )
    try:
        await client.pin_chat_message(
            chat_id, message.message_id, disable_notification=True
        )
    except TelegramError as exc:
        logger.warning("Could not pin the session board: %s", exc, chat_id=chat_id)
    return message.message_id


async def _delete(client: TelegramClient, chat_id: int, message_id: int) -> None:
    try:
        await client.delete_message(chat_id, message_id)
    except TelegramError as exc:
        logger.debug("Could not delete a session board message: %s", exc)


async def _sync_board(
    client: TelegramClient,
    chat_id: int,
    windows: Sequence[WindowRef],
    *,
    now_please: bool = False,
    repost: bool = False,
) -> None:
    """Bring one chat's board up to date, within its limits."""
    board = _boards.setdefault(chat_id, Board())
    now = time.monotonic()
    if now < board.blocked_until and not now_please:
        return
    listed = [window for window in windows if _is_listed(window)]
    current = {canonical_window_id(w.window_id) for w in listed if w.topic_eligible}
    due = not board.posted_at or now - board.posted_at >= _POST_INTERVAL
    repost = repost or not board.message_id or (bool(current - board.known) and due)
    threads = _open_topics(chat_id)
    # An opened or closed topic changes what a button does, so it cannot wait.
    urgent = now_please or repost or board.outage or board.open_topics != threads.keys()
    if not urgent and now - board.edited_at < _EDIT_INTERVAL:
        return
    rows = await _build_rows(client, chat_id, listed, threads)
    text, keyboard, view, page = render_board(rows, board.view, board.page)
    shown = (text, keyboard)
    board.open_topics = frozenset(threads)

    if not repost:
        verified = now - board.edited_at < _VERIFY_INTERVAL
        if shown == board.shown and verified and not now_please:
            return
        repost = not await _edit(client, chat_id, board.message_id, text, keyboard)

    if repost:
        previous = board.message_id
        board.message_id = await _post(client, chat_id, text, keyboard)
        board.posted_at = now
        board.known = current
        if previous:
            await _delete(client, chat_id, previous)
        logger.info("Posted the session board", chat_id=chat_id, sessions=len(rows))
    else:
        board.known = board.known & current
    board.shown, board.view, board.page = shown, view, page
    board.outage, board.edited_at = False, now
    _persist()


async def _sync_safely(
    client: TelegramClient,
    chat_id: int,
    windows: Sequence[WindowRef],
    *,
    now_please: bool = False,
    repost: bool = False,
) -> bool:
    """Run one sync; a Telegram error costs a delay, never the poll loop."""
    async with _sync_lock:
        try:
            await _sync_board(
                client, chat_id, windows, now_please=now_please, repost=repost
            )
            return True
        except RetryAfter as exc:
            delay = retry_after_seconds(exc) + _EDIT_INTERVAL
        except TelegramError as exc:
            logger.warning("Session board update failed: %s", exc, chat_id=chat_id)
            delay = _VERIFY_INTERVAL
        _boards[chat_id].blocked_until = time.monotonic() + delay
        return False


async def refresh_boards(
    client: TelegramClient, all_windows: Sequence[WindowRef]
) -> None:
    """Refresh every chat's board from the poll loop's complete listing."""
    global _next_check
    now = time.monotonic()
    if not config.session_board or now < _next_check:
        return
    _next_check = now + _CHECK_INTERVAL
    _ensure_loaded()
    for chat_id in collect_target_chats("") | set(_boards):
        await _sync_safely(client, chat_id, all_windows)


async def note_outage(client: TelegramClient, seconds: float) -> None:
    """Say how long the multiplexer is silent, above the last known buttons."""
    if not config.session_board:
        return
    async with _sync_lock:
        for chat_id, board in _boards.items():
            if board.outage or board.shown is None:
                continue
            board.outage = True
            text = OUTAGE.format(since=_time_tag(int(time.time() - seconds), "t"))
            keyboard = board.shown[1]
            board.shown = (text, keyboard)
            try:
                await _edit(client, chat_id, board.message_id, text, keyboard)
            except TelegramError as exc:
                logger.warning("Could not note the outage: %s", exc, chat_id=chat_id)


async def _refresh_now(
    client: TelegramClient, chat_id: int, *, repost: bool = False
) -> bool:
    windows = await _list_windows()
    if windows is None:
        return False
    return await _sync_safely(client, chat_id, windows, now_please=True, repost=repost)


async def _list_windows() -> list[WindowRef] | None:
    # Lazy: importing the reconciliation seam at module load forms a cycle
    # (same reason as topic_orchestration.still_adoptable).
    from ...multiplexer.reconciliation import list_windows_for_reconciliation

    return await list_windows_for_reconciliation(tmux_manager)


# ── /board and the buttons ─────────────────────────────────────────────────


async def board_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Post the board again and pin it, wherever the command was typed."""
    user, message = update.effective_user, update.message
    if user is None or message is None or not config.is_user_allowed(user.id):
        return
    if not config.session_board:
        await safe_reply(message, BOARD_OFF)
        return
    _ensure_loaded()
    client: TelegramClient = PTBTelegramClient(context.bot)
    posted = await _refresh_now(client, message.chat.id, repost=True)
    if not posted:
        await safe_reply(message, "⚠ Could not post the board, try again in a moment")
    elif message.message_thread_id is not None:
        await safe_reply(message, BOARD_POSTED)


async def drop_pin_notice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Delete the "pinned a message" line that posting a board leaves behind."""
    message = update.message
    if message is None or message.pinned_message is None:
        return
    _ensure_loaded()
    # The update can overtake the pin call that caused it: wait for that sync,
    # which records the new board's id.
    async with _sync_lock:
        board = _boards.get(message.chat.id)
    if board and board.message_id == message.pinned_message.message_id:
        client: TelegramClient = PTBTelegramClient(context.bot)
        await _delete(client, message.chat.id, message.message_id)


@register(CB_BOARD_OPEN, CB_BOARD_PAGE)
async def handle_board_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Route the board's buttons. The dispatcher has checked the allow-list."""
    query, user = update.callback_query, update.effective_user
    if query is None or query.data is None or query.message is None or user is None:
        return
    _ensure_loaded()
    client: TelegramClient = PTBTelegramClient(context.bot)
    chat_id = query.message.chat.id

    if query.data.startswith(CB_BOARD_PAGE):
        view, _, page = query.data[len(CB_BOARD_PAGE) :].rpartition(":")
        board = _boards.setdefault(chat_id, Board())
        board.view, board.page = view, int(page) if page.isdigit() else 0
        await query.answer()
        await _refresh_now(client, chat_id)
        return

    digest = query.data[len(CB_BOARD_OPEN) :]
    windows = await _list_windows() or []
    window = next((w for w in windows if window_digest(w.window_id) == digest), None)
    if window is None:
        await query.answer(SESSION_GONE)
    elif thread_router.has_window(window.window_id):
        await query.answer(ALREADY_OPEN)
    elif not window.topic_eligible:
        await query.answer(SESSION_UNNAMED, show_alert=True)
    else:
        # Answered first: opening takes several round-trips and Telegram drops
        # an unanswered press within seconds.
        await query.answer(OPENING)
        if not await open_topic_from_announcement(
            client, window.window_id, user.id, chat_id
        ):
            await rate_limit_send_message(client, chat_id, ANNOUNCE_FAILED)
    await _refresh_now(client, chat_id)
