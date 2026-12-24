"""What an agent left running beside its turn: commands, monitors, other agents.

A turn can end while the work goes on, and the agent wakes up by itself when a
task reports back. Transcripts record both ends of every task, so each provider
turns its entries into ``BackgroundChange`` items and this module keeps the
result per window. Nothing is persisted: a reader that starts in the middle of
a session reads the transcript once (``scan_transcript``).

Handlers read it through ``session_state_ports.live_session_state``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .topic_state_registry import topic_state

# Labels wait for the result that says whether the call went to the background,
# and finished tasks can be resumed. Neither list needs to go far back.
_REMEMBERED = 64


@dataclass(frozen=True, slots=True)
class BackgroundChange:
    """One thing a transcript says about background work.

    ``call`` announces a tool call that may go to the background, ``start`` and
    ``stop`` are about a task, ``clear`` ends all of them.
    """

    event: Literal["call", "start", "stop", "clear"]
    id: str = ""
    tool: str = ""
    label: str = ""
    call_id: str = ""
    at: float = 0.0
    expires: float | None = None


@dataclass(frozen=True, slots=True)
class BackgroundTask:
    """A task that is still running."""

    tool: str
    label: str
    started: float
    expires: float | None = None


@dataclass(slots=True)
class _Session:
    session_id: str
    running: dict[str, BackgroundTask] = field(default_factory=dict)
    calls: dict[str, str] = field(default_factory=dict)
    finished: dict[str, str] = field(default_factory=dict)


def _remember[T](items: dict[str, T], key: str, value: T) -> None:
    items.pop(key, None)
    items[key] = value
    while len(items) > _REMEMBERED:
        del items[next(iter(items))]


class BackgroundWork:
    """The running background tasks of every followed window."""

    def __init__(self) -> None:
        self._sessions: dict[str, _Session] = {}

    def follows(self, window_id: str, session_id: str) -> bool:
        """Whether this session's past is already known."""
        session = self._sessions.get(window_id)
        return session is not None and session.session_id == session_id

    def seed(
        self, window_id: str, session_id: str, changes: Iterable[BackgroundChange]
    ) -> None:
        """Start following a session whose past is *changes*."""
        self._sessions[window_id] = _Session(session_id)
        self.apply(window_id, session_id, changes)

    def apply(
        self, window_id: str, session_id: str, changes: Iterable[BackgroundChange]
    ) -> None:
        """Take in new changes of a followed session."""
        if not self.follows(window_id, session_id):
            return
        session = self._sessions[window_id]
        for change in changes:
            if change.event == "call":
                _remember(session.calls, change.id, change.label)
            elif change.event == "start":
                self._start(session, change)
            elif change.event == "stop":
                task = session.running.pop(change.id, None)
                if task is not None:
                    _remember(session.finished, change.id, task.label)
            else:
                session.running.clear()

    @staticmethod
    def _start(session: _Session, change: BackgroundChange) -> None:
        if change.id in session.running:
            return
        label = (
            change.label
            or session.calls.pop(change.call_id, "")
            or session.finished.get(change.id)
            or change.tool.lower()
        )
        session.running[change.id] = BackgroundTask(
            tool=change.tool,
            label=label,
            started=change.at,
            expires=change.expires,
        )

    def running(self, window_id: str) -> list[BackgroundTask] | None:
        """The tasks still running, oldest first; None when nobody knows."""
        session = self._sessions.get(window_id)
        if session is None:
            return None
        now = time.time()
        tasks = [
            task
            for task in session.running.values()
            if task.expires is None or now < task.expires
        ]
        return sorted(tasks, key=lambda task: task.started)

    def forget(self, window_id: str) -> None:
        """Stop following a window."""
        self._sessions.pop(window_id, None)

    def forget_session(self, session_id: str) -> None:
        """Have a session's past read again."""
        for window_id, session in list(self._sessions.items()):
            if session.session_id == session_id:
                self.forget(window_id)


background_work = BackgroundWork()


@topic_state.register("window")
def _forget_window(window_id: str) -> None:
    background_work.forget(window_id)


def scan_transcript(
    path: str | Path,
    end: int,
    markers: tuple[bytes, ...],
    read: Callable[[list[dict[str, Any]]], list[BackgroundChange]],
) -> list[BackgroundChange]:
    """Read the changes in the first *end* bytes of a transcript.

    Transcripts reach hundreds of megabytes, so only lines that contain one of
    *markers* are parsed. Blocking: call it in a thread.
    """
    changes: list[BackgroundChange] = []
    position = 0
    try:
        with open(path, "rb") as transcript:
            for line in transcript:
                position += len(line)
                if position > end:
                    break
                if not any(marker in line for marker in markers):
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    changes.extend(read([entry]))
    except OSError:
        return []
    return changes
