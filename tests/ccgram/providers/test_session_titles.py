"""Each CLI names its sessions in its own place."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ccgram.providers.antigravity import AntigravityProvider
from ccgram.providers.claude import ClaudeProvider
from ccgram.providers.codex import CodexProvider
from ccgram.providers.gemini import GeminiProvider


def test_claude_prefers_the_name_the_user_gave(tmp_path: Path) -> None:
    transcript = tmp_path / "s.jsonl"
    lines = [
        {"type": "user", "message": {"content": 'mentions "ai-title" only'}},
        {"type": "ai-title", "aiTitle": "First"},
        {"type": "ai-title", "aiTitle": "Generated"},
    ]
    transcript.write_text("\n".join(map(json.dumps, lines)))
    provider = ClaudeProvider()
    assert provider.session_title("s", str(transcript)) == "Generated"

    lines.insert(1, {"type": "custom-title", "customTitle": "Mine"})
    transcript.write_text("\n".join(map(json.dumps, lines)))
    assert provider.session_title("s", str(transcript)) == "Mine"
    assert provider.session_title("s", str(tmp_path / "missing")) == ""


def test_codex_uses_the_latest_index_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    provider = CodexProvider()
    assert provider.session_title("abc", "") == ""
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "session_index.jsonl").write_text(
        '{"id": "abc", "thread_name": "Old"}\n'
        '{"id": "other", "thread_name": "Other"}\n'
        '{"id": "abc", "thread_name": "New"}\n'
    )
    assert provider.session_title("abc", "") == "New"


def test_antigravity_uses_its_conversation_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    brain = tmp_path / "brain"
    brain.mkdir()
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "conversation_metadata.json").write_text(
        json.dumps({"conversations": {"abc": {"summary": {"Title": "Storage"}}}})
    )
    monkeypatch.setenv("CCGRAM_ANTIGRAVITY_DATA_DIR", str(brain))
    assert AntigravityProvider().session_title("abc", "") == "Storage"
    assert AntigravityProvider().session_title("nope", "") == ""


def test_agents_without_titles_have_none() -> None:
    assert GeminiProvider().session_title("abc", "") == ""
