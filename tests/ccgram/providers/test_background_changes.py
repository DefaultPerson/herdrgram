"""How Claude Code and Codex transcripts record background work."""

import json
from pathlib import Path
from typing import Any

import pytest

from ccgram.background_work import BackgroundChange, scan_transcript
from ccgram.providers.claude import ClaudeProvider
from ccgram.providers.claude_background import read_background_changes
from ccgram.providers.codex import CodexProvider

STAMP = "2026-01-01T00:00:00.000Z"
AT = 1767225600.0


def _result(call_id: str = "c1", **result: Any) -> dict[str, Any]:
    return {
        "type": "user",
        "timestamp": STAMP,
        "message": {"content": [{"type": "tool_result", "tool_use_id": call_id}]},
        "toolUseResult": result,
    }


def _notice(body: str) -> str:
    return f"<task-notification>\n<task-id>t1</task-id>\n{body}\n</task-notification>"


def _queued(body: str) -> dict[str, Any]:
    return {
        "type": "queue-operation",
        "operation": "enqueue",
        "timestamp": STAMP,
        "content": _notice(body),
    }


def _scan(
    provider: ClaudeProvider | CodexProvider, entries: list[dict], tmp_path: Path
) -> list[BackgroundChange]:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries)
    )
    return scan_transcript(
        transcript,
        transcript.stat().st_size,
        provider.background_markers,
        provider.background_changes,
    )


def _started(task_id: str, tool: str, **kwargs: Any) -> BackgroundChange:
    return BackgroundChange("start", task_id, tool=tool, at=AT, **kwargs)


@pytest.mark.parametrize(
    ("entry", "change"),
    [
        (
            _result(backgroundTaskId="t1", stdout=""),
            _started("t1", "Bash", call_id="c1"),
        ),
        (
            _result(status="async_launched", agentId="a1", description="Write tests"),
            _started("a1", "Agent", call_id="c1", label="Write tests"),
        ),
        (
            _result(status="async_launched", taskId="w1", workflowName="review"),
            _started("w1", "Workflow", call_id="c1", label="review"),
        ),
        (
            _result(taskId="m1", timeoutMs=60_000, persistent=False),
            _started("m1", "Monitor", call_id="c1", expires=AT + 60),
        ),
        (
            _result(taskId="m1", timeoutMs=60_000, persistent=True),
            _started("m1", "Monitor", call_id="c1"),
        ),
        (
            _result(resumedAgentId="a1", success=True),
            _started("a1", "Agent", call_id="c1"),
        ),
        (
            _result(task_id="t1", message="Successfully stopped task: t1"),
            BackgroundChange("stop", "t1"),
        ),
        (
            _queued("<status>completed</status><summary>done</summary>"),
            BackgroundChange("stop", "t1"),
        ),
        (
            _queued('<summary>Agent "Write tests" was paused by the user</summary>'),
            BackgroundChange("stop", "t1"),
        ),
        (
            _queued('<summary>Agent "Write tests" is working again</summary>'),
            _started("t1", "Agent", label="Write tests"),
        ),
        (
            {
                "type": "user",
                "timestamp": STAMP,
                "origin": {"kind": "task-notification"},
                "message": {"content": _notice("<status>failed</status>")},
            },
            BackgroundChange("stop", "t1"),
        ),
        (
            {
                "type": "attachment",
                "timestamp": STAMP,
                "attachment": {
                    "type": "queued_command",
                    "commandMode": "task-notification",
                    "prompt": _notice("<status>completed</status>"),
                },
            },
            BackgroundChange("stop", "t1"),
        ),
        (
            {
                "type": "attachment",
                "timestamp": STAMP,
                "attachment": {
                    "type": "task_status",
                    "taskId": "a1",
                    "taskType": "local_agent",
                    "description": "Write tests",
                    "status": "running",
                },
            },
            _started("a1", "Agent", label="Write tests"),
        ),
        (
            {
                "type": "attachment",
                "attachment": {
                    "type": "task_status",
                    "taskId": "a1",
                    "status": "completed",
                },
            },
            BackgroundChange("stop", "a1"),
        ),
    ],
    ids=[
        "command",
        "agent",
        "workflow",
        "monitor",
        "persistent-monitor",
        "resumed-agent",
        "stopped-by-the-agent",
        "ended",
        "paused",
        "working-again",
        "ended-between-turns",
        "ended-mid-turn",
        "running-after-compaction",
        "ended-after-compaction",
    ],
)
def test_claude_change(entry: dict[str, Any], change: BackgroundChange) -> None:
    assert read_background_changes([entry]) == [change]


@pytest.mark.parametrize(
    "entry",
    [
        _queued("<event>tests: 3 of 5</event><summary>news</summary>"),
        {**_result(backgroundTaskId="t1"), "isSidechain": True},
        _result(stdout="ok"),
        {"type": "user", "toolUseResult": "Error: no", "message": {"content": []}},
        {"type": "user", "message": {"content": _notice("<status>x</status>")}},
        {**_queued("<status>completed</status>"), "operation": "dequeue"},
        {
            "type": "queue-operation",
            "operation": "enqueue",
            "content": "why does <task-notification> show up?",
        },
        {"type": "assistant", "message": {"content": "text"}},
    ],
    ids=[
        "monitor-event",
        "a-subagent's-own",
        "plain-result",
        "error",
        "quoted-by-a-person",
        "dequeued",
        "a-prompt",
        "no-calls",
    ],
)
def test_claude_entry_without_a_change(entry: dict[str, Any]) -> None:
    assert read_background_changes([entry]) == []


def test_claude_scan_finds_everything_the_reader_does(tmp_path: Path) -> None:
    call = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": "c1",
                    "name": "Bash",
                    "input": {"command": "make", "description": "Build it"},
                },
                {"type": "tool_use", "id": "c2", "name": "Read", "input": {}},
            ]
        },
    }
    entries = [
        call,
        _result(backgroundTaskId="t1"),
        _result(status="async_launched", agentId="a1", description="Write tests"),
        _result(taskId="m1", timeoutMs=60_000, persistent=False),
        _result(resumedAgentId="a1"),
        _result(task_id="a1", message="Successfully stopped task: a1"),
        _queued("<status>completed</status>"),
    ]
    expected = read_background_changes(entries)
    assert expected[0] == BackgroundChange("call", "c1", label="Build it")
    assert len(expected) == len(entries)

    assert _scan(ClaudeProvider(), entries, tmp_path) == expected


def _activity(kind: str) -> dict[str, Any]:
    return {
        "type": "event_msg",
        "payload": {
            "type": "item_completed",
            "started_at_ms": 5_000,
            "item": {
                "type": "SubAgentActivity",
                "kind": kind,
                "agent_path": "/root/write_tests",
            },
        },
    }


def test_codex_subagents_live_until_the_turn_ends(tmp_path: Path) -> None:
    start = BackgroundChange(
        "start", "/root/write_tests", tool="Agent", label="write tests", at=5
    )
    entries = [
        _activity("started"),
        _activity("interacted"),
        _activity("completed"),
        {"type": "event_msg", "payload": {"type": "agent_message"}},
        {"type": "response_item", "payload": {"type": "task_complete"}},
        {"type": "event_msg", "payload": {"type": "turn_aborted"}},
        {"type": "event_msg", "payload": {"type": "task_complete"}},
    ]
    expected = [
        start,
        start,
        BackgroundChange("stop", "/root/write_tests"),
        BackgroundChange("clear"),
        BackgroundChange("clear"),
    ]
    assert CodexProvider().background_changes(entries) == expected

    assert _scan(CodexProvider(), entries, tmp_path) == expected
