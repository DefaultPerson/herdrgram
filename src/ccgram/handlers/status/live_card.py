"""The one live message a topic shows while its agent works.

Every provider used to look different: Claude's spinner line changed every
second, Codex showed a motionless "working", Antigravity posted each thought as
a permanent message. A topic now carries a single card with the same shape for
all of them::

    ⚙️ Working · 2m 10s · 14 steps
    💬 The parser is fixed, running the tests now.
    💻 Run the parser tests

The middle line is the last thing the agent said or thought, the bottom one
what it is doing about it. Nothing older is kept: the card answers "what is it
doing now", and the answer itself comes as a message.

This module owns what the card says and how often it may change; sending,
editing and deleting the message stay in ``status_bubble``.

Two rules keep it honest and cheap:

  - the card is drawn only by the status poll, while the agent is reported
    working. Tool calls and thoughts merely update the turn recorded here, so a
    burst of fifty tool calls costs no more Telegram calls than one, and a late
    transcript entry can never resurrect a finished card;
  - refreshes share one budget per chat. All topics of a private chat (or a
    group) count against the same Telegram limit, so the interval grows with
    the number of topics working in that chat, and again after a flood reply.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from ...claude_task_state import build_subagent_label, get_subagent_names
from ...expandable_quote import EXPANDABLE_QUOTE_END, EXPANDABLE_QUOTE_START
from ...topic_state_registry import topic_state
from ..callback_data import IDLE_STATUS_TEXT

WORKING = "⚙️ Working"
WAITING = "✋ Waiting for input"
COMPACTING = "🗜 Compacting context"
_LIVE_HEADERS = (WORKING, WAITING, COMPACTING)
_FINISHED_PREFIXES = (IDLE_STATUS_TEXT, "✓ Done")

_COMMENT_PREFIX = "💬 "
_THOUGHT_PREFIX = "💭 "
_MAX_THOUGHT = 160
_WHITESPACE_RE = re.compile(r"\s+")
# The task list under the card already shows these calls' effect.
_TASK_TOOLS = frozenset({"TaskCreate", "TaskUpdate", "TaskList"})

# Seconds between card edits when one topic of the chat is working. Telegram
# allows about one message per second in a private chat and twenty per minute
# in a group; answers need most of that room.
_REFRESH_INTERVAL = 3.0
_GROUP_REFRESH_INTERVAL = 6.0
# A topic counts as working for the shared budget this long after its last edit.
_SHARE_WINDOW = 60.0
# After an answer or a finished turn the backend may report "working" for a
# moment longer. Drawing a card then would flash it under the final answer.
_HOLD_SECONDS = 3.0
_FLOOD_PENALTY_SECONDS = 600.0
_MAX_FLOOD_FACTOR = 8

_MINUTE = 60
_HOUR = 3600

CardKey = tuple[int, int]
"""(user_id, thread_id_or_0), the key of ``status_bubble``'s message record."""


@dataclass(slots=True)
class Turn:
    """What the agent has done since it last went idle."""

    window_id: str
    started: float
    steps: int = 0
    said: str = ""
    step: str = ""

    def say(self, line: str) -> None:
        """Show *line*; the step before it is over."""
        self.said = line
        self.step = ""


_turns: dict[CardKey, Turn] = {}
_held_until: dict[CardKey, float] = {}
_refreshed: dict[CardKey, tuple[int, float]] = {}
# chat_id → (interval multiplier, when it expires)
_flood: dict[int, tuple[int, float]] = {}


def reset_for_testing() -> None:
    """Drop every turn, hold and budget record."""
    _turns.clear()
    _held_until.clear()
    _refreshed.clear()
    _flood.clear()


# ── Recording a turn ───────────────────────────────────────────────────────


def _turn(key: CardKey, window_id: str) -> Turn:
    turn = _turns.get(key)
    if turn is None or turn.window_id != window_id:
        turn = _turns[key] = Turn(window_id=window_id, started=time.monotonic())
    return turn


def record_step(
    key: CardKey, window_id: str, text: str, tool_name: str | None = None
) -> None:
    """Count one tool call and show it. Ignored right after a turn ended."""
    if is_held(key) and key not in _turns:
        return
    turn = _turn(key, window_id)
    turn.steps += 1
    if tool_name not in _TASK_TOOLS and text:
        turn.step = text


def record_comment(key: CardKey, window_id: str, text: str) -> None:
    """Show what the agent just told the user about its work."""
    if is_held(key) and key not in _turns:
        return
    if text.strip():
        _turn(key, window_id).say(f"{_COMMENT_PREFIX}{text.strip()}")


def record_thought(key: CardKey, window_id: str, text: str) -> None:
    """Show the latest thought."""
    if is_held(key) and key not in _turns:
        return
    plain = text.replace(EXPANDABLE_QUOTE_START, "").replace(EXPANDABLE_QUOTE_END, "")
    plain = _WHITESPACE_RE.sub(" ", plain).strip()
    if not plain:
        return
    if len(plain) > _MAX_THOUGHT:
        plain = plain[:_MAX_THOUGHT].rstrip() + "…"
    _turn(key, window_id).say(f"{_THOUGHT_PREFIX}{plain}")


def forget(key: CardKey) -> None:
    """Drop the turn and any hold: the topic starts over."""
    _turns.pop(key, None)
    _held_until.pop(key, None)


@topic_state.register("topic")
def clear_topic(user_id: int, thread_id: int | None = None) -> None:
    """Forget everything about a topic that is going away."""
    key = (user_id, thread_id or 0)
    forget(key)
    _refreshed.pop(key, None)


def hold(key: CardKey) -> None:
    """Keep a new card from being drawn for a moment."""
    _held_until[key] = time.monotonic() + _HOLD_SECONDS


def is_held(key: CardKey) -> bool:
    """Whether the card is held back right now."""
    return time.monotonic() < _held_until.get(key, 0.0)


# ── Rendering ──────────────────────────────────────────────────────────────


def is_live(text: str) -> bool:
    """Whether *text* is a card of a turn still in progress."""
    return text.startswith(_LIVE_HEADERS)


def is_finished(text: str) -> bool:
    """Whether *text* announces the end of a turn."""
    return text.startswith(_FINISHED_PREFIXES)


def _format_duration(seconds: float) -> str:
    total = int(seconds)
    if total < _MINUTE:
        return f"{total}s"
    if total < _HOUR:
        return f"{total // _MINUTE}m {total % _MINUTE:02d}s"
    return f"{total // _HOUR}h {total % _HOUR // _MINUTE:02d}m"


def _coarse(seconds: float) -> int:
    """Round down so the clock alone rarely changes the card."""
    if seconds < _MINUTE:
        step = 5
    elif seconds < 10 * _MINUTE:
        step = 10
    else:
        step = 30
    return int(seconds) // step * step


def _stats(turn: Turn, *, live: bool) -> list[str]:
    elapsed = time.monotonic() - turn.started
    seconds = _coarse(elapsed) if live else int(elapsed)
    parts = [_format_duration(seconds)] if seconds else []
    if turn.steps:
        parts.append(f"{turn.steps} step{'' if turn.steps == 1 else 's'}")
    return parts


def _header(raw_status: str) -> str:
    lowered = raw_status.lower()
    if "waiting for input" in lowered:
        return WAITING
    return COMPACTING if "compacting" in lowered else WORKING


def render_live(key: CardKey, window_id: str, raw_status: str) -> str:
    """Render the card of a working agent, opening its turn if needed."""
    turn = _turn(key, window_id)
    parts = [_header(raw_status), *_stats(turn, live=True)]
    subagents = build_subagent_label(get_subagent_names(window_id))
    if subagents:
        parts.append(subagents)
    lines = [" · ".join(parts), turn.said, turn.step]
    return "\n".join(line for line in lines if line)


def render_finished(key: CardKey, text: str) -> str:
    """Close the turn and add what it took to the first line of *text*."""
    turn = _turns.pop(key, None)
    hold(key)
    if turn is None:
        return text
    first, newline, rest = text.partition("\n")
    return " · ".join([first, *_stats(turn, live=False)]) + newline + rest


# ── Refresh budget ─────────────────────────────────────────────────────────


def note_flood(chat_id: int) -> None:
    """Slow this chat's cards down after Telegram answered with a flood wait."""
    now = time.monotonic()
    factor, until = _flood.get(chat_id, (1, 0.0))
    if now >= until:
        factor = 1
    _flood[chat_id] = (
        min(_MAX_FLOOD_FACTOR, factor * 2),
        now + _FLOOD_PENALTY_SECONDS,
    )


def may_refresh(chat_id: int, key: CardKey) -> bool:
    """Whether this topic's card may cost the chat one more Telegram call now."""
    now = time.monotonic()
    last = _refreshed.get(key)
    if last is None:
        return True
    working = {
        other
        for other, (chat, at) in _refreshed.items()
        if chat == chat_id and now - at < _SHARE_WINDOW
    } | {key}
    interval = _GROUP_REFRESH_INTERVAL if chat_id < 0 else _REFRESH_INTERVAL
    factor, until = _flood.get(chat_id, (1, 0.0))
    if now < until:
        interval *= factor
    return now - last[1] >= interval * len(working)


def note_refresh(chat_id: int, key: CardKey) -> None:
    """Charge one card update to the chat's budget."""
    _refreshed[key] = (chat_id, time.monotonic())
