"""Read background work out of Claude Code transcripts.

A task starts with the result of the call that launched it and ends with a
``<task-notification>``, which Claude Code queues the moment the task is over,
even in the middle of a turn. A task the agent stops itself, and a monitor that
runs into its timeout, get no notification.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from ..background_work import BackgroundChange

# Every line that can hold a change contains one of these.
MARKERS = (
    b'"name":"Bash"',
    b'"name":"Monitor"',
    b"backgroundTaskId",
    b"async_launched",
    b'"timeoutMs"',
    b"resumedAgentId",
    b"task-notification",
    b'"task_status"',
    b"stopped task",
)

_TASK_TOOLS = {
    "local_bash": "Bash",
    "local_agent": "Agent",
    "local_workflow": "Workflow",
    "monitor": "Monitor",
}
_NOTICE = "<task-notification>"
_NOTICE_ID = re.compile(r"<task-id>(.*?)</task-id>")
_NOTICE_STATUS = re.compile(r"<status>(.*?)</status>")
_NOTICE_SUMMARY = re.compile(r"<summary>(.*?)</summary>", re.DOTALL)
_QUOTED = re.compile(r'"(.+)"', re.DOTALL)


def _timestamp(entry: dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(entry.get("timestamp"))).timestamp()
    except ValueError:
        return 0.0


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def _read_notices(text: str, at: float) -> list[BackgroundChange]:
    if not text.lstrip().startswith(_NOTICE):
        return []
    changes: list[BackgroundChange] = []
    for notice in text.split(_NOTICE)[1:]:
        task_id = _NOTICE_ID.search(notice)
        if task_id is None:
            continue
        found = _NOTICE_SUMMARY.search(notice)
        summary = found[1] if found else ""
        if _NOTICE_STATUS.search(notice) or "was paused by the user" in summary:
            changes.append(BackgroundChange("stop", task_id[1]))
        elif "is working again" in summary:
            name = _QUOTED.search(summary)
            changes.append(
                BackgroundChange(
                    "start",
                    task_id[1],
                    tool="Agent",
                    label=name[1] if name else "",
                    at=at,
                )
            )
        # Anything else is news from a task that keeps running.
    return changes


def _read_calls(content: object) -> list[BackgroundChange]:
    if not isinstance(content, list):
        return []
    return [
        BackgroundChange(
            "call",
            str(block.get("id", "")),
            label=str((block.get("input") or {}).get("description") or ""),
        )
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "tool_use"
        and block.get("name") in ("Bash", "Monitor")
    ]


def _read_result(
    result: dict[str, Any], call_id: str, at: float
) -> BackgroundChange | None:
    """What the result of a tool call says about a background task."""

    def start(task_id: object, tool: str, **kwargs: Any) -> BackgroundChange:
        return BackgroundChange(
            "start", str(task_id), tool=tool, call_id=call_id, at=at, **kwargs
        )

    if task_id := result.get("backgroundTaskId"):
        return start(task_id, "Bash")
    if result.get("status") == "async_launched":
        if agent_id := result.get("agentId"):
            return start(agent_id, "Agent", label=str(result.get("description") or ""))
        if task_id := result.get("taskId"):
            label = result.get("summary") or result.get("workflowName")
            return start(task_id, "Workflow", label=str(label or ""))
    timeout = result.get("timeoutMs")
    if (task_id := result.get("taskId")) and isinstance(timeout, int | float):
        expires = None if result.get("persistent") else at + timeout / 1000
        return start(task_id, "Monitor", expires=expires)
    if agent_id := result.get("resumedAgentId"):
        return start(agent_id, "Agent")
    if (task_id := result.get("task_id")) and "stopped task" in str(
        result.get("message", "")
    ):
        return BackgroundChange("stop", str(task_id))
    return None


def _read_user(entry: dict[str, Any], at: float) -> list[BackgroundChange]:
    content = (entry.get("message") or {}).get("content")
    if is_notice(entry):
        return _read_notices(_text(content), at)
    result = entry.get("toolUseResult")
    if not isinstance(result, dict) or not isinstance(content, list):
        return []
    call_id = next(
        (
            str(block.get("tool_use_id", ""))
            for block in content
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ),
        "",
    )
    change = _read_result(result, call_id, at)
    return [change] if change else []


def _read_attachment(attachment: object, at: float) -> list[BackgroundChange]:
    if not isinstance(attachment, dict):
        return []
    if attachment.get("commandMode") == "task-notification":
        return _read_notices(_text(attachment.get("prompt")), at)
    if attachment.get("type") != "task_status":
        return []
    # Listed again after the context was compacted.
    task_id = str(attachment.get("taskId", ""))
    if attachment.get("status") != "running":
        return [BackgroundChange("stop", task_id)]
    return [
        BackgroundChange(
            "start",
            task_id,
            tool=_TASK_TOOLS.get(str(attachment.get("taskType")), "Bash"),
            label=str(attachment.get("description") or ""),
            at=at,
        )
    ]


def is_notice(entry: dict[str, Any]) -> bool:
    """Whether a background task, not a person, opened this turn."""
    origin = entry.get("origin")
    return isinstance(origin, dict) and origin.get("kind") == "task-notification"


def read_background_changes(entries: list[dict[str, Any]]) -> list[BackgroundChange]:
    """The background work that starts and ends in *entries*."""
    changes: list[BackgroundChange] = []
    for entry in entries:
        # An agent's own background work is not the session's.
        if entry.get("isSidechain"):
            continue
        at = _timestamp(entry)
        match entry.get("type"):
            case "assistant":
                changes += _read_calls((entry.get("message") or {}).get("content"))
            case "user":
                changes += _read_user(entry, at)
            case "attachment":
                changes += _read_attachment(entry.get("attachment"), at)
            case "queue-operation" if entry.get("operation") == "enqueue":
                changes += _read_notices(str(entry.get("content", "")), at)
    return changes
