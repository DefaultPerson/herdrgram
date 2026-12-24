"""Tell General that a session without a topic waits for the user.

A session with a topic shows its prompt there. Any other could wait unnoticed,
with nothing but a red button on the session board. So with the board on
(``CCGRAM_SESSION_BOARD``) its prompt is posted to General, with sound::

    store/support needs you

    > Which database should the report use?
    > ❯ 1. Postgres
    >   2. SQLite
    [🧵 Open topic]

The message is deleted once the session no longer waits or has a topic. Both
the posting and the deletion wait a little: a prompt answered at the desk within
seconds is not worth a sound, and a state that flickers for one listing is not
an answer. The messages persist to ``waiting_alerts.json``, so a restart neither
repeats nor orphans them.
"""

from __future__ import annotations

import html
import json
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from ... import window_query
from ...config import config
from ...multiplexer import multiplexer as tmux_manager
from ...multiplexer.base import canonical_window_id
from ...providers import get_provider_for_window
from ...telegram_client import TelegramClient
from ...telegram_rate_limiter import NO_RETRY_RATE_LIMIT_ARGS
from ...thread_router import thread_router
from ...utils import atomic_write_json
from ..callback_data import CB_BOARD_OPEN
from .session_board import session_name, window_digest
from .topic_announce import BUTTON_OPEN
from .topic_orchestration import collect_target_chats

if TYPE_CHECKING:
    from ...multiplexer.base import WindowRef

logger = structlog.get_logger()

_STORE_NAME = "waiting_alerts.json"

# Seconds a session must wait before it is announced, and must be done waiting
# before the announcement goes away.
_POST_DELAY = 30.0
_DELETE_DELAY = 5.0
_MAX_PROMPT = 600

WAITING = "<b>{name}</b> needs you"
ANSWERED = "<b>{name}</b> no longer waits"


@dataclass(slots=True)
class _Alert:
    name: str
    # chat id → message id
    messages: dict[int, int]
    answered_at: float | None = None


_alerts: dict[str, _Alert] = {}
_waiting_since: dict[str, float] = {}
_loaded_from: Path | None = None


def reset_for_testing() -> None:
    """Forget every alert so a test can point ``config_dir`` elsewhere."""
    global _loaded_from
    _alerts.clear()
    _waiting_since.clear()
    _loaded_from = None


def _store_path() -> Path:
    return config.config_dir / _STORE_NAME


def _ensure_loaded() -> None:
    global _loaded_from
    path = _store_path()
    if _loaded_from == path:
        return
    _loaded_from = path
    _alerts.clear()
    try:
        for window_id, entry in json.loads(path.read_text()).items():
            messages = {int(c): int(m) for c, m in entry["messages"].items()}
            _alerts[window_id] = _Alert(str(entry["name"]), messages)
    except OSError, ValueError, TypeError, KeyError, AttributeError:
        return


def _persist() -> None:
    data = {
        window_id: {
            "name": alert.name,
            "messages": {str(chat): msg for chat, msg in alert.messages.items()},
        }
        for window_id, alert in _alerts.items()
    }
    try:
        atomic_write_json(_store_path(), data)
    except OSError:
        logger.warning("Could not persist the waiting alerts")


async def _read_prompt(window: WindowRef) -> str:
    """What the agent asks, as its terminal shows it. Empty if unreadable."""
    pane = await tmux_manager.capture_pane(window.window_id)
    if not pane:
        return ""
    name = window_query.get_window_provider(window.window_id) or window.native_agent
    provider = get_provider_for_window(window.window_id, provider_name=name or None)
    status = provider.parse_terminal_status(pane)
    if status is None or not status.is_interactive:
        return ""
    lines = [line.rstrip() for line in status.raw_text.splitlines()]
    # The key hints mean nothing on a phone, the rules only take up lines.
    lines = [
        line
        for line in lines
        if line.strip("─ ") and not line.lower().endswith("esc to cancel")
    ]
    margin = min((len(line) - len(line.lstrip()) for line in lines), default=0)
    prompt = "\n".join(line[margin:] for line in lines)
    return f"{prompt[:_MAX_PROMPT]}…" if len(prompt) > _MAX_PROMPT else prompt


async def _post(client: TelegramClient, window: WindowRef) -> _Alert | None:
    name = html.escape(session_name(window))
    text = WAITING.format(name=name)
    if prompt := await _read_prompt(window):
        text += f"\n\n<blockquote>{html.escape(prompt)}</blockquote>"
    data = f"{CB_BOARD_OPEN}{window_digest(window.window_id)}"
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton(BUTTON_OPEN, callback_data=data)]]
    )
    messages: dict[int, int] = {}
    for chat_id in collect_target_chats(""):
        try:
            message = await client.send_message(
                chat_id,
                text,
                parse_mode="HTML",
                reply_markup=keyboard,
                rate_limit_args=NO_RETRY_RATE_LIMIT_ARGS,
            )
        except TelegramError as exc:
            logger.warning("Could not post a waiting alert: %s", exc)
        else:
            messages[chat_id] = message.message_id
    if not messages:
        return None
    logger.info("Posted a waiting alert for window %s", window.window_id)
    return _Alert(name, messages)


async def _withdraw(client: TelegramClient, alert: _Alert) -> None:
    """Delete the alert, or defuse one Telegram no longer lets us delete."""
    for chat_id, message_id in alert.messages.items():
        try:
            if await client.delete_message(chat_id, message_id):
                continue
        except TelegramError as exc:
            logger.debug("Could not delete a waiting alert: %s", exc)
        try:
            await client.edit_message_text(
                ANSWERED.format(name=alert.name),
                chat_id=chat_id,
                message_id=message_id,
                parse_mode="HTML",
            )
        except TelegramError as exc:
            logger.debug("Could not rewrite a waiting alert: %s", exc)


async def refresh_waiting_alerts(
    client: TelegramClient, all_windows: Sequence[WindowRef]
) -> None:
    """Post and withdraw alerts from the poll loop's complete listing."""
    if not config.session_board:
        return
    _ensure_loaded()
    now = time.monotonic()
    waiting = {
        canonical_window_id(window.window_id): window
        for window in all_windows
        if window.agent_state == "blocked"
        and window.topic_eligible
        and not thread_router.has_window(window.window_id)
    }
    for window_id, alert in list(_alerts.items()):
        if window_id in waiting:
            alert.answered_at = None
        elif alert.answered_at is None:
            alert.answered_at = now
        elif now - alert.answered_at >= _DELETE_DELAY:
            del _alerts[window_id]
            await _withdraw(client, alert)
            _persist()

    for window_id in _waiting_since.keys() - waiting.keys():
        del _waiting_since[window_id]
    for window_id, window in waiting.items():
        since = _waiting_since.setdefault(window_id, now)
        if window_id in _alerts or now - since < _POST_DELAY:
            continue
        # A failed posting is tried again after the same delay.
        _waiting_since[window_id] = now
        if alert := await _post(client, window):
            _alerts[window_id] = alert
            _persist()
