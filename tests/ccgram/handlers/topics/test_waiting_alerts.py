"""A session without a topic that waits for the user is announced in General."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import BadRequest, TimedOut

from ccgram.handlers.topics import waiting_alerts
from ccgram.handlers.topics.session_board import window_digest
from ccgram.multiplexer.base import WindowRef
from ccgram.telegram_client import FakeTelegramClient

CHAT = 42
WINDOW = "herdr-session-v1-" + "a" * 64
RULE = "─" * 60
PROMPT = f"""\
❯ Ask me something
{RULE}
  Ask · Database

  Which <database> should it use?
  ❯ 1. Postgres
    2. SQLite

  ↑/↓ to navigate · enter to select · esc to cancel
"""


def _window(state: str = "blocked", **overrides) -> WindowRef:
    fields = {
        "window_id": WINDOW,
        "window_name": "support",
        "cwd": "/p",
        "native_agent": "claude",
        "agent_state": state,
        "location": "store/support",
    }
    return WindowRef(**{**fields, **overrides})


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    waiting_alerts.reset_for_testing()
    client = FakeTelegramClient()
    client.returns["send_message"] = MagicMock(message_id=500)
    client.returns["delete_message"] = True
    state = SimpleNamespace(now=1000.0, bound=False, client=client, path=tmp_path)
    monkeypatch.setattr(waiting_alerts.config, "config_dir", tmp_path)
    monkeypatch.setattr(waiting_alerts.config, "session_board", True)
    monkeypatch.setattr(waiting_alerts.time, "monotonic", lambda: state.now)
    monkeypatch.setattr(waiting_alerts, "collect_target_chats", lambda _wid: {CHAT})
    monkeypatch.setattr(
        waiting_alerts,
        "window_query",
        MagicMock(get_window_provider=MagicMock(return_value="claude")),
    )
    monkeypatch.setattr(
        waiting_alerts,
        "thread_router",
        MagicMock(has_window=lambda _wid: state.bound),
    )
    state.mux = MagicMock(capture_pane=AsyncMock(return_value=PROMPT))
    monkeypatch.setattr(waiting_alerts, "tmux_manager", state.mux)

    async def tick(seconds: float, *windows: WindowRef) -> list[str]:
        state.now += seconds
        before = len(client.calls)
        await waiting_alerts.refresh_waiting_alerts(client, windows)
        return [call.method for call in client.calls[before:]]

    state.tick = tick
    yield state
    waiting_alerts.reset_for_testing()


async def test_prompt_is_posted_with_sound_and_deleted_once_answered(env) -> None:
    assert await env.tick(0, _window()) == []
    assert await env.tick(29, _window()) == [], "answered at the desk by then"
    assert await env.tick(1, _window()) == ["send_message"]
    sent = env.client.last_call("send_message").kwargs
    assert sent["text"] == (
        "<b>store/support</b> needs you\n\n<blockquote>"
        "Ask · Database\nWhich &lt;database&gt; should it use?\n"
        "❯ 1. Postgres\n  2. SQLite</blockquote>"
    )
    assert "disable_notification" not in sent
    assert "message_thread_id" not in sent
    button = sent["reply_markup"].inline_keyboard[0][0]
    assert button.callback_data == f"bd:open:{window_digest(WINDOW)}"

    assert await env.tick(600, _window()) == [], "said once"
    assert await env.tick(1, _window("working")) == []
    assert await env.tick(5, _window("working")) == ["delete_message"]
    assert env.client.last_call("delete_message").kwargs["message_id"] == 500


async def test_a_flicker_is_not_an_answer(env) -> None:
    await env.tick(0, _window())
    await env.tick(30, _window())
    await env.tick(1, _window("unknown"))
    assert await env.tick(1, _window()) == []
    assert await env.tick(60, _window()) == []


async def test_opening_the_topic_or_ending_the_session_removes_it(env) -> None:
    await env.tick(0, _window())
    await env.tick(30, _window())
    env.bound = True
    await env.tick(1, _window())
    assert await env.tick(5, _window()) == ["delete_message"]

    env.bound = False
    await env.tick(0, _window())
    assert await env.tick(30, _window()) == ["send_message"]
    await env.tick(1)
    assert await env.tick(5) == ["delete_message"]


async def test_only_sessions_the_user_can_open_are_announced(env) -> None:
    windows = (_window(topic_eligible=False), _window("done"), _window("idle"))
    for window in windows:
        await env.tick(0, window)
        assert await env.tick(60, window) == []


async def test_restart_neither_repeats_nor_orphans_an_alert(env) -> None:
    await env.tick(0, _window())
    await env.tick(30, _window())
    waiting_alerts.reset_for_testing()
    await env.tick(1, _window())
    assert await env.tick(60, _window()) == []
    await env.tick(1)
    assert await env.tick(5) == ["delete_message"]


async def test_telegram_errors_are_retried_or_defused(env) -> None:
    env.client.set_side_effect("send_message", [TimedOut(), MagicMock(message_id=501)])
    await env.tick(0, _window())
    assert await env.tick(30, _window()) == ["send_message"]
    assert await env.tick(29, _window()) == []
    assert await env.tick(1, _window()) == ["send_message"]

    env.client.set_side_effect("delete_message", [BadRequest("can't be deleted")])
    await env.tick(1)
    assert await env.tick(5) == ["delete_message", "edit_message_text"]
    text = env.client.last_call("edit_message_text").kwargs["text"]
    assert text == "<b>store/support</b> no longer waits"


async def test_unreadable_screen_still_gets_an_alert(env) -> None:
    env.mux.capture_pane.return_value = None
    await env.tick(0, _window())
    await env.tick(30, _window())
    text = env.client.last_call("send_message").kwargs["text"]
    assert text == "<b>store/support</b> needs you"


async def test_silent_without_the_board(env, monkeypatch) -> None:
    monkeypatch.setattr(waiting_alerts.config, "session_board", False)
    await env.tick(0, _window())
    assert await env.tick(60, _window()) == []
