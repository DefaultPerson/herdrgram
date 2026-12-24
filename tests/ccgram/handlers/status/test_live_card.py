"""One live card per topic: same look for every agent, bounded Telegram cost."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ccgram.expandable_quote import format_expandable_quote
from ccgram.handlers.messaging_pipeline import message_queue
from ccgram.handlers.messaging_pipeline.message_task import (
    ContentTask,
    StatusUpdateTask,
)
from ccgram.handlers.status import live_card, status_bubble
from ccgram.telegram_client import FakeTelegramClient

USER, THREAD, CHAT, WINDOW = 1, 10, 42, "@0"
KEY = (USER, THREAD)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    now = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(live_card.time, "monotonic", lambda: now.value)
    return now


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch):
    live_card.reset_for_testing()
    status_bubble._status_msg_info.clear()
    monkeypatch.setattr(status_bubble, "_status_store", None)
    router = MagicMock()
    router.resolve_chat_id.return_value = CHAT
    monkeypatch.setattr(status_bubble, "thread_router", router)
    monkeypatch.setattr(message_queue, "thread_router", router)

    async def _no_wait(_chat_id: int) -> None:
        return None

    monkeypatch.setattr(
        "ccgram.handlers.messaging_pipeline.message_sender.rate_limit_send", _no_wait
    )
    yield
    live_card.reset_for_testing()
    status_bubble._status_msg_info.clear()


@pytest.fixture
def client() -> FakeTelegramClient:
    fake = FakeTelegramClient()
    sent = iter(range(100, 999))
    fake.returns["send_message"] = lambda **_kw: MagicMock(message_id=next(sent))
    return fake


def _content(kind: str, text: str, role: str = "assistant") -> ContentTask:
    return ContentTask(
        window_id=WINDOW,
        parts=(text,),
        content_type=kind,  # type: ignore[arg-type]
        role=role,  # type: ignore[arg-type]
        thread_id=THREAD,
        chat_id=CHAT,
        tool_use_id="t" if kind.startswith("tool") else None,
    )


async def _deliver(client: FakeTelegramClient, task: ContentTask) -> None:
    await message_queue._handle_content_task(
        client, USER, task, asyncio.Queue(), asyncio.Lock()
    )


async def _poll(client: FakeTelegramClient, text: str = "⚙️ working") -> None:
    await status_bubble.process_status_update(
        client,
        USER,
        StatusUpdateTask(window_id=WINDOW, text=text, thread_id=THREAD, transient=True),
    )


def _shown() -> str:
    return status_bubble._status_msg_info[KEY][2]


def _methods(client: FakeTelegramClient) -> list[str]:
    return [call.method for call in client.calls]


@pytest.mark.parametrize(
    "status",
    [
        "⚙️ Topsy-turvying… (4m 33s · ↓ 13.4k tokens)",
        "⚙️ working",
        "⚡ 2/5 steps · Running command... 7s",
    ],
    ids=["claude", "codex", "antigravity"],
)
async def test_every_agent_gets_the_same_card(client, clock, status: str) -> None:
    await _deliver(client, _content("tool_use", "💻 **bash**: `ls`"))
    clock.value += 72
    await _poll(client, status)
    assert _shown() == "⚙️ Working · 1m 10s · 1 step\n💻 **bash**: `ls`"


async def test_tool_calls_and_thoughts_cost_no_telegram_calls(client, clock) -> None:
    for n in range(50):
        await _deliver(client, _content("thinking", f"thought number {n}"))
        await _deliver(client, _content("tool_use", f"tool {n}"))
        await _deliver(client, _content("tool_result", "ok"))
    assert client.calls == []

    await _poll(client)
    assert _methods(client) == ["send_message"]
    assert "50 steps" in _shown()
    assert _shown().splitlines()[1:] == ["💭 thought number 49", "tool 49"]


async def test_comments_live_on_the_card_and_answers_in_the_chat(client, clock) -> None:
    await _deliver(client, _content("tool_use", "💻 **bash**: `ls`"))
    await _deliver(client, replace(_content("text", "Now the tests."), is_comment=True))
    assert client.calls == []
    await _poll(client)
    assert _shown().splitlines()[1:] == ["💬 Now the tests."]

    clock.value += 60
    tool = replace(
        _content("tool_use", "💻 **bash**: `make test`"),
        tool_name="Bash",
        label="Run the\nunit tests",
    )
    await _deliver(client, tool)
    await _poll(client)
    assert _shown().splitlines()[1:] == ["💬 Now the tests.", "💻 Run the unit tests"]

    await _deliver(client, _content("text", "All green."))
    assert "All green." in [call.kwargs.get("text") for call in client.calls]


async def test_spinner_seconds_do_not_edit_the_card(client, clock) -> None:
    for second in range(60):
        await _poll(client, f"⚙️ Musing… ({second}s · ↑ {second} tokens)")
        clock.value += 1
    assert _methods(client).count("send_message") == 1
    assert _methods(client).count("edit_message_text") <= 12


async def test_topics_of_one_chat_share_the_refresh_budget(client, clock) -> None:
    for tick in range(120):
        for thread in range(6):
            key = (USER, thread)
            live_card.record_step(key, WINDOW, f"tool {tick}")
            if live_card.may_refresh(CHAT, key):
                live_card.note_refresh(CHAT, key)
                client.calls.append(MagicMock(method=f"topic-{thread}"))
        clock.value += 1
    # Six busy topics, two minutes: one edit per three seconds for all of them,
    # plus the first card of each, and nobody is starved.
    assert len(client.calls) <= 120 / 3 + 6
    per_topic = [_methods(client).count(f"topic-{n}") for n in range(6)]
    assert min(per_topic) >= 5


async def test_flood_reply_slows_the_cards_down_for_a_while(clock) -> None:
    live_card.note_refresh(CHAT, KEY)
    live_card.note_flood(CHAT)
    clock.value += 4
    assert not live_card.may_refresh(CHAT, KEY)
    clock.value += 3
    assert live_card.may_refresh(CHAT, KEY)
    clock.value += 600
    live_card.note_refresh(CHAT, KEY)
    clock.value += 3
    assert live_card.may_refresh(CHAT, KEY)


async def test_answer_goes_below_and_the_card_returns_only_if_work_goes_on(
    client, clock
) -> None:
    await _poll(client)
    await _deliver(client, _content("text", "Intermediate answer"))
    assert _methods(client) == ["send_message", "send_message", "delete_message"]
    assert KEY not in status_bubble._status_msg_info

    clock.value += 1
    await _poll(client)
    assert KEY not in status_bubble._status_msg_info
    clock.value += 5
    await _poll(client)
    assert _shown().startswith("⚙️ Working")


async def test_finished_card_keeps_the_stats_and_stays_last(client, clock) -> None:
    await _deliver(client, _content("tool_use", "tool"))
    await _poll(client)
    clock.value += 95
    await _poll(client, "✓ Ready")
    assert _shown() == "✓ Ready · 1m 35s · 1 step"

    await _deliver(client, _content("text", "Final answer"))
    assert _shown() == "✓ Ready · 1m 35s · 1 step"
    texts = [c.kwargs["text"] for c in client.calls if c.method == "send_message"]
    assert texts[-2:] == ["Final answer", "✓ Ready · 1m 35s · 1 step"]


async def test_late_events_do_not_reopen_a_finished_turn(client, clock) -> None:
    await _deliver(client, _content("tool_use", "tool"))
    await _poll(client)
    await _poll(client, "✓ Ready")
    before = len(client.calls)
    await _deliver(client, _content("tool_use", "late tool"))
    await _poll(client)
    assert len(client.calls) == before
    assert live_card._turns == {}


async def test_only_answers_notify(client, clock) -> None:
    await _poll(client)
    await _deliver(client, _content("text", "👤 typed at the desk", role="user"))
    await _deliver(client, _content("text", "Answer"))
    sends = [c.kwargs for c in client.calls if c.method == "send_message"]
    assert [bool(s.get("disable_notification")) for s in sends] == [True, True, False]


async def test_idle_topic_closes_a_card_nobody_closed(client, clock) -> None:
    await _poll(client)
    assert status_bubble.settle_idle_card(USER, THREAD) is True
    await _poll(client, "✓ Ready")
    assert status_bubble.settle_idle_card(USER, THREAD) is False


async def test_restart_adopts_the_card_on_screen(client, clock, tmp_path: Path) -> None:
    store = tmp_path / "status_messages.json"
    status_bubble.load_status_messages(store)
    await _poll(client)
    message_id = status_bubble._status_msg_info[KEY][0]

    status_bubble._status_msg_info.clear()
    live_card.reset_for_testing()
    status_bubble.load_status_messages(store)
    await _deliver(client, _content("tool_use", "after restart"))
    await _poll(client)
    edit = client.last_call("edit_message_text")
    assert edit is not None
    assert edit.kwargs["message_id"] == message_id
    assert client.call_count("send_message") == 1


@pytest.mark.parametrize("content", ["", "{", '{"a": 1}', "[[1, 2]]"])
def test_unreadable_store_is_ignored(tmp_path: Path, content: str) -> None:
    store = tmp_path / "status_messages.json"
    store.write_text(content)
    status_bubble.load_status_messages(store)
    assert status_bubble._status_msg_info == {}
    status_bubble._track(KEY, (5, WINDOW, "text", CHAT))
    assert json.loads(store.read_text()) == [[USER, THREAD, 5, WINDOW, "text", CHAT]]


def test_thoughts_are_one_short_line_and_replace_each_other(clock) -> None:
    live_card.record_thought(KEY, WINDOW, format_expandable_quote("first"))
    live_card.record_thought(KEY, WINDOW, "**second**\n\n" + "x" * 500)
    card = live_card.render_live(KEY, WINDOW, "working").splitlines()
    assert len(card) == 2
    assert card[1].startswith("💭 **second** xxx")
    assert len(card[1]) < 170


@pytest.mark.parametrize(
    ("status", "header"),
    [
        ("⚙️ waiting for input", "✋ Waiting for input"),
        ("✻ Compacting conversation…", "🗜 Compacting context"),
        ("anything else", "⚙️ Working"),
    ],
)
def test_header_names_the_state(clock, status: str, header: str) -> None:
    assert live_card.render_live(KEY, WINDOW, status) == header


def test_subagents_are_named(clock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_card, "get_subagent_names", lambda _wid: ["write-tests"])
    assert "🤖 write-tests" in live_card.render_live(KEY, WINDOW, "working")
