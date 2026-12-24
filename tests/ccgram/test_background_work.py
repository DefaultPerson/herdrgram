"""What a window has running beside its turn."""

import json
import time
from pathlib import Path

import pytest

from ccgram.background_work import (
    BackgroundChange,
    BackgroundWork,
    background_work,
    scan_transcript,
)
from ccgram.topic_state_registry import topic_state

WINDOW, SESSION = "@0", "session-1"


@pytest.fixture
def work() -> BackgroundWork:
    followed = BackgroundWork()
    followed.seed(WINDOW, SESSION, [])
    return followed


def _labels(work: BackgroundWork) -> list[str]:
    return [task.label for task in work.running(WINDOW) or []]


def test_a_task_is_named_by_the_call_that_launched_it(work: BackgroundWork) -> None:
    work.apply(WINDOW, SESSION, [BackgroundChange("call", "c1", label="Build it")])
    assert _labels(work) == []
    work.apply(
        WINDOW,
        SESSION,
        [
            BackgroundChange("start", "b1", tool="Bash", call_id="c1", at=20),
            BackgroundChange("start", "b2", tool="Bash", call_id="gone", at=10),
        ],
    )
    assert _labels(work) == ["bash", "Build it"]
    work.apply(WINDOW, SESSION, [BackgroundChange("stop", "b2")])
    assert _labels(work) == ["Build it"]


def test_a_resumed_task_keeps_its_name(work: BackgroundWork) -> None:
    start = BackgroundChange("start", "a1", tool="Agent", label="Write tests", at=1)
    again = BackgroundChange("start", "a1", tool="Agent", at=5)
    work.apply(WINDOW, SESSION, [start, BackgroundChange("stop", "a1"), again, again])
    assert [(t.label, t.started) for t in work.running(WINDOW) or []] == [
        ("Write tests", 5)
    ]


def test_a_task_with_a_timeout_ends_without_a_word(work: BackgroundWork) -> None:
    now = time.time()
    work.apply(
        WINDOW,
        SESSION,
        [
            BackgroundChange("start", "m1", tool="Monitor", label="a", expires=now - 1),
            BackgroundChange(
                "start", "m2", tool="Monitor", label="b", expires=now + 60
            ),
        ],
    )
    assert _labels(work) == ["b"]


def test_clear_ends_everything(work: BackgroundWork) -> None:
    starts = [BackgroundChange("start", str(n), tool="Agent") for n in range(3)]
    work.apply(WINDOW, SESSION, [*starts, BackgroundChange("clear")])
    assert work.running(WINDOW) == []


def test_only_the_followed_session_counts(work: BackgroundWork) -> None:
    start = BackgroundChange("start", "a1", tool="Agent")
    work.apply(WINDOW, "another", [start])
    work.apply("@1", SESSION, [start])
    assert work.running(WINDOW) == []
    assert work.running("@1") is None

    work.apply(WINDOW, SESSION, [start])
    work.forget_session("another")
    assert work.follows(WINDOW, SESSION)
    work.forget_session(SESSION)
    assert not work.follows(WINDOW, SESSION)
    assert work.running(WINDOW) is None


def test_a_closed_window_is_forgotten() -> None:
    background_work.seed("@77", SESSION, [BackgroundChange("start", "a", tool="Agent")])
    topic_state.clear_window("@77")
    assert background_work.running("@77") is None


def _read(entries: list[dict]) -> list[BackgroundChange]:
    return [BackgroundChange("start", entry["id"]) for entry in entries]


def test_scan_reads_marked_lines_up_to_the_offset(tmp_path: Path) -> None:
    lines = [
        json.dumps({"id": "a", "mark": 1}),
        json.dumps({"id": "b"}),
        '{"mark" broken',
        '["mark"]',
        json.dumps({"id": "c", "mark": 1}),
        json.dumps({"id": "d", "mark": 1}),
    ]
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("\n".join(lines) + "\n")
    end = len("\n".join(lines[:5])) + 1

    changes = scan_transcript(transcript, end, (b'"mark"',), _read)
    assert [change.id for change in changes] == ["a", "c"]
    assert scan_transcript(tmp_path / "none", 10, (b"x",), _read) == []
