"""Reports of background tasks share one silent message."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from ccgram.delivery_contract import DeliveryOutcome
from ccgram.handlers.messaging_pipeline import background_reports, message_queue
from ccgram.handlers.messaging_pipeline.background_reports import (
    close_reports,
    deliver_report,
)
from ccgram.handlers.messaging_pipeline.message_task import ContentTask
from ccgram.telegram_client import FakeTelegramClient

USER, THREAD, CHAT = 1, 10, 42


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch):
    background_reports._open.clear()
    monkeypatch.setattr(background_reports, "keep_status_last", AsyncMock())
    monkeypatch.setattr(message_queue, "keep_status_last", AsyncMock())
    monkeypatch.setattr(
        "ccgram.handlers.messaging_pipeline.message_sender.rate_limit_send",
        AsyncMock(),
    )
    yield
    background_reports._open.clear()


@pytest.fixture
def client() -> FakeTelegramClient:
    fake = FakeTelegramClient()
    sent = iter(range(100, 999))
    fake.returns["send_message"] = lambda **_kw: MagicMock(message_id=next(sent))
    return fake


def _task(text: str, *, window: str = "@0", report: bool = True) -> ContentTask:
    return ContentTask(
        window_id=window,
        parts=(text,),
        content_type="text",
        thread_id=THREAD,
        chat_id=CHAT,
        is_report=report,
    )


async def _deliver(client: FakeTelegramClient, task: ContentTask) -> None:
    await message_queue._handle_content_task(
        client, USER, task, asyncio.Queue(), asyncio.Lock()
    )


def _methods(client: FakeTelegramClient) -> list[str]:
    return [call.method for call in client.calls]


async def test_the_latest_report_is_on_top_and_the_rest_are_folded(client) -> None:
    for text in ("Lint is **green**.", "Tests run.", "Build is up."):
        await _deliver(client, _task(text))

    assert _methods(client) == [
        "send_message",
        "edit_message_text",
        "edit_message_text",
    ]
    assert client.calls[0].kwargs["disable_notification"] is True
    edit = client.calls[-1].kwargs
    assert edit["message_id"] == 100
    head, _, rest = edit["text"].partition("\n\n")
    assert head == "🕓 Build is up."
    assert rest.strip() == "Tests run.\n\nLint is green."
    assert "expandable_blockquote" in [entity.type for entity in edit["entities"]]


async def test_an_answer_or_a_prompt_starts_a_new_message(client) -> None:
    await _deliver(client, _task("one"))
    await _deliver(client, _task("The answer", report=False))
    await _deliver(client, _task("two"))
    close_reports(USER, THREAD)
    await _deliver(client, _task("three"))
    assert _methods(client) == ["send_message"] * 4
    sounds = [not c.kwargs.get("disable_notification") for c in client.calls]
    assert sounds == [False, True, False, False]


async def test_a_full_message_and_another_window_start_a_new_one(client) -> None:
    for _ in range(7):
        await _deliver(client, _task("x" * 490))
    assert _methods(client).count("send_message") == 2
    await _deliver(client, _task("other", window="@1"))
    assert _methods(client).count("send_message") == 3


async def test_a_deleted_message_is_replaced(client, monkeypatch) -> None:
    await _deliver(client, _task("one"))
    monkeypatch.setattr(
        background_reports, "edit_with_fallback", AsyncMock(return_value=False)
    )
    await _deliver(client, _task("two"))
    assert _methods(client) == ["send_message", "send_message"]
    assert client.calls[-1].kwargs["text"] == "🕓 two"


async def test_a_failed_send_is_reported(client, monkeypatch) -> None:
    monkeypatch.setattr(
        background_reports, "rate_limit_send_message", AsyncMock(return_value=None)
    )
    outcome = await deliver_report(client, USER, CHAT, _task("one"))
    assert outcome is DeliveryOutcome.FAILED
    assert background_reports._open == {}
