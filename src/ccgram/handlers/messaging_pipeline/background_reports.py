"""One silent message for what an agent says while it waits for background work.

Every task that ends wakes the agent, and it writes "CI is running, waiting".
As messages these lines bury the answers, and each one makes a sound. They
share one message instead: the latest on top, the earlier ones folded below.
The next prompt or answer closes it, and later reports open another.

Lost records after a restart only mean that a new message is opened.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import structlog

from ...delivery_contract import DeliveryOutcome
from ...entity_formatting import convert_to_entities
from ...expandable_quote import format_expandable_quote
from ...telegram_client import TelegramClient
from ...topic_state_registry import topic_state
from ..status.status_bubble import close_finished_turn, keep_status_last
from .message_sender import edit_with_fallback, rate_limit_send_message, send_kwargs
from .message_task import ContentTask, thread_key

logger = structlog.get_logger()

_ICON = "🕓 "
_MAX_TOTAL = 3000


@dataclass(slots=True)
class _Reports:
    window_id: str
    chat_id: int
    message_id: int
    texts: list[str] = field(default_factory=list)


_open: dict[tuple[int, int], _Reports] = {}


def _render(texts: list[str]) -> str:
    *earlier, latest = texts
    if not earlier:
        return f"{_ICON}{latest}"
    # Text inside a quote is not formatted, so its markup has to go.
    plain = (convert_to_entities(text)[0].strip() for text in reversed(earlier))
    return f"{_ICON}{latest}\n\n{format_expandable_quote('\n\n'.join(plain))}"


async def deliver_report(
    client: TelegramClient, user_id: int, chat_id: int, task: ContentTask
) -> DeliveryOutcome:
    """Add a report to the topic's open message, or start one."""
    key = (user_id, thread_key(task.thread_id))
    text = "\n".join(task.parts)
    reports = _open.get(key)
    if (
        reports is not None
        and reports.window_id == task.window_id
        and sum(map(len, reports.texts)) + len(text) <= _MAX_TOTAL
    ):
        texts = [*reports.texts, text]
        if await edit_with_fallback(
            client, reports.chat_id, reports.message_id, _render(texts)
        ):
            reports.texts = texts
            close_finished_turn(user_id, task.thread_id)
            return DeliveryOutcome.DELIVERED
        # Deleted by hand, most likely. Start another one.

    sent = await rate_limit_send_message(
        client,
        chat_id,
        _render([text]),
        disable_notification=True,
        **send_kwargs(task.thread_id),
    )
    if sent is None:
        return DeliveryOutcome.FAILED
    _open[key] = _Reports(task.window_id, chat_id, sent.message_id, [text])
    await keep_status_last(client, user_id, key[1])
    return DeliveryOutcome.DELIVERED


@topic_state.register("topic")
def close_reports(user_id: int, thread_id: int | None = None) -> None:
    """Something else was said in the topic: the next report opens a new message."""
    _open.pop((user_id, thread_key(thread_id)), None)
