"""Tell what an agent wrote for its reader from what it wrote while working.

Between two tool calls agents narrate: "now checking the logs". Those lines
outnumber the answers and are stale a moment later, so they belong on the live
card, not in the chat. ``TurnText`` reads a transcript message by message and
says which ones are such progress.

Three kinds of commentary are answers after all and stay messages:

  - a long one: agents answer a question in the middle of a task and go on
    working, and those answers run to paragraphs while narration does not;
  - the first one after a prompt that arrived while the agent was busy: it is
    the reply to that prompt;
  - the one right before an interactive prompt, which explains the choice. The
    caller takes it from ``comment`` when the prompt appears.

Pure apart from the per-window registry. Live delivery keeps one reader per
topic window; a replay runs a fresh one over the messages it loaded.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ...providers.base import PHASE_COMMENTARY, PHASE_QUEUED
from ...topic_state_registry import topic_state

# Of a week of Claude commentary 98% was under this, and what was over it was
# mostly real answers.
MAX_COMMENT = 500

_PROGRESS_TYPES = frozenset({"tool_use", "tool_result", "thinking"})


@dataclass(slots=True)
class TurnText:
    """Where one session is in its turn."""

    working: bool = False
    asked: bool = False
    comment: str = ""

    def is_progress(
        self, *, role: str, content_type: str, phase: str | None, text: str
    ) -> bool:
        """Read the next transcript message; True when it only shows progress."""
        if content_type in _PROGRESS_TYPES:
            self.working = True
            if content_type == "tool_use":
                self.comment = ""
            return True
        if content_type != "text":
            return False
        self.comment = ""
        if role == "user":
            self.asked = self.working or phase == PHASE_QUEUED
            self.working = False
            return False
        asked, self.asked = self.asked, False
        self.working = phase == PHASE_COMMENTARY
        if not self.working or asked or len(text) > MAX_COMMENT:
            return False
        self.comment = text
        return True


_live: dict[tuple[int, str], TurnText] = {}


def live_turn(user_id: int, window_id: str) -> TurnText:
    """The reader that follows this window for live delivery."""
    return _live.setdefault((user_id, window_id), TurnText())


@topic_state.register("window")
def forget_window(window_id: str) -> None:
    """Drop the readers of a window that is going away."""
    for key in [key for key in _live if key[1] == window_id]:
        del _live[key]


def conversation(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The prompts and answers of a transcript, without the work in between."""
    turn = TurnText()
    kept: list[dict[str, Any]] = []
    for message in messages:
        content_type = str(message.get("content_type", "text"))
        progress = turn.is_progress(
            role=str(message.get("role", "assistant")),
            content_type=content_type,
            phase=message.get("phase"),
            text=str(message.get("text", "")),
        )
        if content_type == "text" and not progress:
            kept.append(message)
    return kept
