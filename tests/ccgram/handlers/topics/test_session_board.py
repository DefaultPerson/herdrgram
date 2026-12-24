"""CCGRAM_SESSION_BOARD: one pinned message listing every running session."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import BadRequest, RetryAfter

from ccgram.handlers.topics import session_board
from ccgram.handlers.topics.session_board import (
    ALREADY_OPEN,
    SESSION_GONE,
    SESSION_UNNAMED,
)
from ccgram.multiplexer.base import WindowRef
from ccgram.telegram_client import FakeTelegramClient

USER, CHAT = 1, 42


def _window(n: int, **overrides) -> WindowRef:
    fields = {
        "window_id": f"herdr-session-v1-{n:064x}",
        "window_name": f"tab-{n}",
        "cwd": "/home/u/store",
        "pane_current_command": "claude",
        "native_session_id": f"session-{n}",
        "native_agent": "claude",
        "agent_state": "idle",
        "location": f"web/tab-{n}",
    }
    return WindowRef(**{**fields, **overrides})


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    session_board.reset_for_testing()
    state = SimpleNamespace(
        now=1000.0, windows=[], bindings=[], titles={}, views={}, path=tmp_path
    )
    monkeypatch.setattr(session_board.config, "config_dir", tmp_path)
    monkeypatch.setattr(session_board.config, "session_board", True)
    monkeypatch.setattr(session_board.config, "allowed_users", {USER})
    monkeypatch.setattr(session_board.time, "monotonic", lambda: state.now)
    monkeypatch.setattr(session_board, "collect_target_chats", lambda _wid: {CHAT})
    monkeypatch.setattr(
        session_board, "_read_title", lambda w: state.titles.get(w.window_id, "")
    )
    monkeypatch.setattr(
        session_board,
        "window_query",
        MagicMock(
            get_window_provider=MagicMock(return_value=None),
            view_window=lambda wid: state.views.get(wid),
        ),
    )
    router = MagicMock()
    router.iter_thread_bindings_with_chat = lambda: iter(state.bindings)
    router.has_window = lambda wid: any(b[3] == wid for b in state.bindings)
    monkeypatch.setattr(session_board, "thread_router", router)
    mux = MagicMock()
    mux.capabilities.native_topic_targets = True
    monkeypatch.setattr(session_board, "tmux_manager", mux)

    async def _list():
        return state.windows

    monkeypatch.setattr(session_board, "_list_windows", _list)
    state.open_topic = AsyncMock(return_value=True)
    monkeypatch.setattr(session_board, "open_topic_from_announcement", state.open_topic)
    yield state
    session_board.reset_for_testing()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FakeTelegramClient:
    fake = FakeTelegramClient()
    ids = iter(range(500, 900))
    fake.returns["send_message"] = lambda **_kw: MagicMock(message_id=next(ids))
    fake.returns["get_me"] = MagicMock(username="my_bot")
    monkeypatch.setattr(session_board, "PTBTelegramClient", lambda _bot: fake)
    return fake


async def _tick(env, client: FakeTelegramClient, seconds: float = 3.0) -> list[str]:
    """Advance the clock, run one poll and return the Telegram calls it made."""
    env.now += seconds
    before = len(client.calls)
    await session_board.refresh_boards(client, env.windows)
    return [c.method for c in client.calls[before:] if c.method != "get_me"]


def _buttons(client: FakeTelegramClient) -> list:
    call = next(
        c
        for c in reversed(client.calls)
        if c.method in ("send_message", "edit_message_text")
    )
    return [b for row in call.kwargs["reply_markup"].inline_keyboard for b in row]


async def _press(env, data: str) -> AsyncMock:
    query = MagicMock(data=data, answer=AsyncMock())
    query.message.chat.id = CHAT
    update = MagicMock(callback_query=query)
    update.effective_user.id = USER
    await session_board.handle_board_callback(update, MagicMock())
    return query.answer


async def test_first_board_is_silent_goes_to_general_and_is_pinned(env, client) -> None:
    env.windows = [_window(1, agent_state="working"), _window(2)]
    assert await _tick(env, client) == ["send_message", "pin_chat_message"]
    sent = client.last_call("send_message").kwargs
    assert sent["text"] == "<b>2 sessions</b> · 1 working"
    assert sent["disable_notification"] is True
    assert "message_thread_id" not in sent
    assert client.last_call("pin_chat_message").kwargs["message_id"] == 500


async def test_open_session_is_a_link_and_a_closed_one_opens(env, client) -> None:
    env.windows = [_window(1), _window(2)]
    env.titles = {env.windows[1].window_id: "Fix the runner"}
    env.bindings = [(USER, CHAT, 77, env.windows[0].window_id)]
    await _tick(env, client)
    linked, closed = _buttons(client)[:2]
    assert (linked.text, linked.url) == (
        "💤🧵 web/tab-1 · claude",
        "https://t.me/my_bot/77",
    )
    assert linked.callback_data is None
    assert closed.text == "💤 web/tab-2 · claude · Fix the runner"
    assert len(closed.callback_data.encode()) <= 64

    await _press(env, closed.callback_data)
    env.open_topic.assert_awaited_once_with(
        client, env.windows[1].window_id, USER, CHAT
    )


async def test_group_topics_use_the_group_link(env, client, monkeypatch) -> None:
    group = -1001234567890
    monkeypatch.setattr(session_board, "collect_target_chats", lambda _wid: {group})
    env.windows = [_window(1)]
    env.bindings = [(USER, group, 7, env.windows[0].window_id)]
    await _tick(env, client)
    assert _buttons(client)[0].url == "https://t.me/c/1234567890/7"


async def test_a_stale_button_never_opens_a_second_topic(env, client) -> None:
    env.windows = [_window(1)]
    await _tick(env, client)
    data = _buttons(client)[0].callback_data
    env.bindings = [(USER, CHAT, 77, env.windows[0].window_id)]

    answer = await _press(env, data)

    answer.assert_awaited_once_with(ALREADY_OPEN)
    env.open_topic.assert_not_awaited()
    assert _buttons(client)[0].url == "https://t.me/my_bot/77"


async def test_ended_and_unnamed_sessions_explain_themselves(env, client) -> None:
    unnamed = _window(3, native_session_id="", topic_eligible=False)
    env.windows = [_window(1), unnamed]
    await _tick(env, client)
    gone, waiting = (b.callback_data for b in _buttons(client)[:2])
    env.windows = [unnamed]
    (await _press(env, gone)).assert_awaited_once_with(SESSION_GONE)
    (await _press(env, waiting)).assert_awaited_once_with(
        SESSION_UNNAMED, show_alert=True
    )
    env.open_topic.assert_not_awaited()


async def test_sessions_the_backend_refuses_for_good_are_not_listed(
    env, client
) -> None:
    env.windows = [
        _window(1, topic_eligible=False),
        _window(2, native_session_id="", topic_eligible=False, location="__main__/1"),
    ]
    await _tick(env, client)
    assert client.last_call("send_message").kwargs["text"] == session_board.EMPTY


async def test_pages(env, client) -> None:
    env.windows = [_window(n) for n in range(23)]
    await _tick(env, client)
    assert [b.text for b in _buttons(client)][-2:] == ["1/3 ↻", "›"]
    assert len(_buttons(client)) == 12

    await _press(env, "bd:pg::2")
    assert [b.text for b in _buttons(client)] == [
        "💤 web/tab-20 · claude",
        "💤 web/tab-21 · claude",
        "💤 web/tab-22 · claude",
        "‹",
        "3/3 ↻",
    ]
    env.windows = env.windows[:5]
    await _tick(env, client, 20)
    assert [b.text for b in _buttons(client)][-1] == "↻ Refresh"


async def test_edits_are_paced_but_an_opened_topic_shows_at_once(env, client) -> None:
    env.windows = [_window(1)]
    await _tick(env, client)
    env.windows = [_window(1, agent_state="working")]
    assert await _tick(env, client) == []
    assert await _tick(env, client, 15) == ["edit_message_text"]

    env.bindings = [(USER, CHAT, 77, env.windows[0].window_id)]
    assert await _tick(env, client) == ["edit_message_text"]
    assert await _tick(env, client) == []


async def test_deleted_board_comes_back_without_any_event(env, client) -> None:
    env.windows = [_window(1)]
    await _tick(env, client)
    client.set_side_effect(
        "edit_message_text",
        [
            BadRequest("Message is not modified"),
            BadRequest("Message to edit not found"),
        ],
    )
    assert await _tick(env, client, 61) == ["edit_message_text"]
    assert await _tick(env, client, 61) == [
        "edit_message_text",
        "send_message",
        "pin_chat_message",
        "delete_message",
    ]


async def test_new_session_posts_the_board_again(env, client) -> None:
    """The only way back after a deletion Telegram did not tell the bot about."""
    env.windows = [_window(1)]
    await _tick(env, client)
    env.windows = [_window(1), _window(2)]
    assert await _tick(env, client, 61) == [
        "send_message",
        "pin_chat_message",
        "delete_message",
    ]
    assert client.last_call("delete_message").kwargs["message_id"] == 500
    # A burst of new sessions costs one posting a minute.
    env.windows = [_window(1), _window(2), _window(3)]
    assert await _tick(env, client, 16) == ["edit_message_text"]
    assert "send_message" in await _tick(env, client, 60)


async def test_restart_keeps_the_message_and_the_page(env, client) -> None:
    env.windows = [_window(n) for n in range(12)]
    await _tick(env, client)
    await _press(env, "bd:pg:idle:1")
    session_board.reset_for_testing()

    assert await _tick(env, client) == ["edit_message_text"]
    edit = client.last_call("edit_message_text").kwargs
    assert edit["message_id"] == 500
    assert _buttons(client)[-1].text == "2/2 ↻"


async def test_command_posts_it_again_from_any_topic(env, client, monkeypatch) -> None:
    reply = AsyncMock()
    monkeypatch.setattr(session_board, "safe_reply", reply)
    env.windows = [_window(1)]
    await _tick(env, client)
    update = MagicMock()
    update.effective_user.id = USER
    update.message.chat.id = CHAT
    update.message.message_thread_id = 9

    await session_board.board_command(update, MagicMock())

    assert client.call_count("send_message") == 2
    assert client.last_call("pin_chat_message").kwargs["message_id"] == 501
    reply.assert_awaited_once()


async def test_only_the_boards_own_pin_notice_is_deleted(env, client) -> None:
    env.windows = [_window(1)]
    await _tick(env, client)
    board_id = session_board._boards[CHAT].message_id

    for pinned, notice in ((board_id + 500, 901), (board_id, 902)):
        message = SimpleNamespace(
            chat=SimpleNamespace(id=CHAT),
            message_id=notice,
            pinned_message=SimpleNamespace(message_id=pinned),
        )
        await session_board.drop_pin_notice(
            SimpleNamespace(message=message), SimpleNamespace(bot=MagicMock())
        )

    deleted = [c.kwargs for c in client.calls if c.method == "delete_message"]
    assert [call["message_id"] for call in deleted] == [902]


async def test_flood_reply_pauses_the_board_and_never_reaches_the_poll_loop(
    env, client
) -> None:
    env.windows = [_window(1)]
    await _tick(env, client)
    client.set_side_effect("edit_message_text", [RetryAfter(30), True])
    env.windows = [_window(1, agent_state="working")]
    assert await _tick(env, client, 16) == ["edit_message_text"]
    assert await _tick(env, client, 40) == []
    assert await _tick(env, client, 6) == ["edit_message_text"]


async def test_off_by_default_and_silent_when_off(env, client, monkeypatch) -> None:
    monkeypatch.setattr(session_board.config, "session_board", False)
    env.windows = [_window(1)]
    assert await _tick(env, client) == []


@pytest.mark.parametrize("content", ["", "[]", '{"42": {}}', '{"x": 1}'])
async def test_unreadable_store_starts_over(env, client, content: str) -> None:
    (env.path / "session_board.json").write_text(content)
    env.windows = [_window(1)]
    assert await _tick(env, client) == ["send_message", "pin_chat_message"]
    stored = json.loads((env.path / "session_board.json").read_text())
    assert stored["42"]["message_id"] == 500


@pytest.mark.parametrize(
    ("window", "title", "label"),
    [
        (_window(1, location="web/5"), "Title", "web/5 · claude · Title"),
        (_window(1, location="", window_name="5"), "", "store 5 · claude"),
        (_window(1, location="", window_name=""), "Title", "store · claude · Title"),
        (_window(1), "tab-1", "web/tab-1 · claude"),
        (_window(1, native_agent="antigravity"), "", "web/tab-1 · agy"),
        (_window(1, location="", window_name="Claude ▸ x"), "", "Claude ▸ x"),
    ],
)
async def test_labels_tell_sessions_apart(
    env, client, window, title: str, label: str
) -> None:
    env.windows, env.titles = [window], {window.window_id: title}
    await _tick(env, client)
    assert _buttons(client)[0].text == f"💤 {label}"


async def test_text_lists_what_changed_and_buttons_carry_the_state(env, client) -> None:
    transcript = env.path / "t.jsonl"
    transcript.write_text("{}")
    os.utime(transcript, (1_800_000_030, 1_800_000_030))
    states = ("idle", "done", "working", "blocked", "done", "")
    env.windows = [_window(n, agent_state=s) for n, s in enumerate(states)]
    env.windows[1] = _window(1, agent_state="done", location="a&b/tab-1")
    env.bindings = [(USER, CHAT, 77, env.windows[4].window_id)]
    env.views = {env.windows[1].window_id: SimpleNamespace(transcript_path=transcript)}
    await _tick(env, client)

    header, quote = client.last_call("send_message").kwargs["text"].split("\n\n")
    assert header == "<b>6 sessions</b> · 1 needs you · 1 working · 2 finished"
    assert quote.startswith("<blockquote>") and quote.endswith("</blockquote>")
    assert quote[len("<blockquote>") : -len("</blockquote>")].split("\n") == [
        "<b>web/tab-3</b> needs you",
        '<b>a&amp;b/tab-1</b> finished <tg-time unix="1800000000" format="r">'
        "15.01 08:00 UTC</tg-time>",
        '<a href="https://t.me/my_bot/77"><b>web/tab-4</b></a> finished',
    ]
    rows = _buttons(client)[4:10]
    assert [b.text[0] for b in rows] == ["💤", "✅", "⏳", "✋", "✅", "▫"]
    assert [b.api_kwargs.get("style") for b in rows] == [
        None,
        "success",
        "primary",
        "danger",
        "success",
        None,
    ]


async def test_filter_narrows_the_list_until_nothing_matches(env, client) -> None:
    env.windows = [_window(1, agent_state="done"), _window(2), _window(3)]
    await _tick(env, client)
    assert [b.text for b in _buttons(client)][:3] == ["• All", "Finished", "Idle"]

    await _press(env, _buttons(client)[1].callback_data)
    assert [b.text for b in _buttons(client)] == [
        "All",
        "• Finished",
        "Idle",
        "✅ web/tab-1 · claude",
        "↻ Refresh",
    ]
    env.windows = [_window(1), _window(2), _window(3)]
    await _tick(env, client, 16)
    assert len(_buttons(client)) == 4, "every session again, and no filter to offer"


async def test_outage_is_noted_once_and_cleared_by_the_next_listing(
    env, client
) -> None:
    env.windows = [_window(1)]
    await _tick(env, client)
    buttons = _buttons(client)

    for _ in range(3):
        await session_board.note_outage(client, 31)
    assert client.call_count("edit_message_text") == 1
    assert "is not answering" in client.last_call("edit_message_text").kwargs["text"]
    assert _buttons(client) == buttons

    assert await _tick(env, client) == ["edit_message_text"]
    text = client.last_call("edit_message_text").kwargs["text"]
    assert text == "<b>1 session</b>"
