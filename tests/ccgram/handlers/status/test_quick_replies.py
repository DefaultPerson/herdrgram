"""CCGRAM_QUICK_REPLIES: one-tap messages under a finished turn."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ccgram.config import Config
from ccgram.handlers.status import status_bar_actions as actions
from ccgram.handlers.status import status_bubble

USER, CHAT, THREAD, WINDOW = 1, 42, 7, "@5"
REPLIES = {"Go on": "continue", "/compact": "/compact", "Close": "/close"}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    actions._quick_sent_at.clear()
    state = SimpleNamespace(
        now=1000.0,
        provider="claude",
        send=AsyncMock(return_value=(True, "")),
        close=AsyncMock(return_value=None),
        say=AsyncMock(),
    )
    monkeypatch.setattr(actions.config, "quick_replies", dict(REPLIES))
    monkeypatch.setattr(actions.time, "monotonic", lambda: state.now)
    monkeypatch.setattr(actions, "send_telegram_to_window", state.send)
    monkeypatch.setattr(actions, "safe_send", state.say)
    monkeypatch.setattr(actions, "user_owns_window", lambda *_a: True)
    monkeypatch.setattr("ccgram.handlers.cleanup.close_topic", state.close)
    monkeypatch.setattr(
        actions,
        "window_query",
        MagicMock(get_window_provider=lambda _wid: state.provider),
    )
    monkeypatch.setattr(
        actions,
        "thread_router",
        MagicMock(
            resolve_window_for_thread=lambda *_a: WINDOW,
            get_display_name=lambda _wid: "support",
        ),
    )

    async def press(data: str) -> AsyncMock:
        query = MagicMock(data=data, answer=AsyncMock())
        query.message.chat.id = CHAT
        update = MagicMock(callback_query=query)
        update.effective_user.id = USER
        update.effective_message.message_thread_id = THREAD
        monkeypatch.setattr(actions, "get_thread_id", lambda _update: THREAD)
        await actions._dispatch(update, MagicMock(user_data={}))
        return query.answer

    state.press = press
    yield state
    actions._quick_sent_at.clear()


def _row(finished: bool = True) -> list:
    markup = status_bubble.build_status_keyboard(WINDOW, finished=finished)
    return [button.text for button in markup.inline_keyboard[0]]


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [
        ("", {}),
        ("Продолжай|/compact|Закрыть=/close", None),
        (" a = b c |", {"a": "b c"}),
    ],
)
def test_setting(monkeypatch, tmp_path, raw: str, parsed: dict | None) -> None:
    monkeypatch.setenv("CCGRAM_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "0:test")
    monkeypatch.setenv("ALLOWED_USERS", "1")
    monkeypatch.setenv("CCGRAM_QUICK_REPLIES", raw)
    if parsed is None:
        parsed = {
            "Продолжай": "Продолжай",
            "/compact": "/compact",
            "Закрыть": "/close",
        }
    assert Config().quick_replies == parsed


def test_shown_only_under_a_finished_turn(env) -> None:
    assert _row() == ["Go on", "/compact", "Close"]
    assert "Go on" not in _row(finished=False)


@pytest.mark.parametrize(
    ("provider", "labels"),
    [
        ("codex", ["Go on", "/compact", "Close"]),
        ("antigravity", ["Go on", "Close"]),
        ("shell", None),
    ],
)
def test_only_what_the_agent_understands(env, provider: str, labels) -> None:
    env.provider = provider
    if labels is None:
        assert "Go on" not in _row()
    else:
        assert _row() == labels


async def test_a_reply_is_sent_once_and_leaves_an_echo(env) -> None:
    data = actions.build_quick_replies(WINDOW)[0].callback_data
    (await env.press(data)).assert_awaited_once_with("↩ Sent")
    # No thread id: the echo of the text is what shows the press in the topic.
    env.send.assert_awaited_once_with(USER, WINDOW, None, "continue")
    (await env.press(data)).assert_awaited_once_with("Already sent")
    env.now += 5
    await env.press(data)
    assert env.send.await_count == 2


async def test_a_refused_reply_can_be_pressed_again(env) -> None:
    env.send.return_value = (False, "Agent exited")
    data = actions.build_quick_replies(WINDOW)[0].callback_data
    (await env.press(data)).assert_awaited_once_with("Agent exited", show_alert=True)
    await env.press(data)
    assert env.send.await_count == 2


async def test_close_retires_the_topic_and_reports_a_refusal(env) -> None:
    data = actions.build_quick_replies(WINDOW)[2].callback_data
    await env.press(data)
    assert env.close.await_args.args[1:] == (USER, THREAD, CHAT, WINDOW, "support")
    env.send.assert_not_awaited()
    env.say.assert_not_awaited()

    env.now += 10
    env.close.return_value = "Telegram would not"
    await env.press(data)
    assert env.say.await_args.args[2] == "Telegram would not"


async def test_a_reply_no_longer_configured_sends_nothing(env, monkeypatch) -> None:
    data = actions.build_quick_replies(WINDOW)[0].callback_data
    monkeypatch.setattr(actions.config, "quick_replies", {"Other": "other"})
    (await env.press(data)).assert_awaited_once_with(
        "This button has expired", show_alert=True
    )
    env.send.assert_not_awaited()
