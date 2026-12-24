import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ccgram.handlers.messaging_pipeline import message_routing
from ccgram.handlers.messaging_pipeline.message_routing import handle_new_message
from ccgram.handlers.telegram_origin import (
    clear_pending_telegram_injections,
    remember_telegram_injection,
)
from ccgram.handlers.messaging_pipeline import turn_text
from ccgram.session_monitor import NewMessage


def _make_msg(
    *,
    text: str = "hello",
    content_type: str = "text",
    phase: str | None = None,
    tool_name: str = "",
    tool_use_id: str = "",
    role: str = "assistant",
    is_complete: bool = True,
    session_id: str = "sess-1",
) -> NewMessage:
    return NewMessage(
        session_id=session_id,
        text=text,
        content_type=content_type,
        phase=phase,
        tool_name=tool_name,
        tool_use_id=tool_use_id,
        role=role,
        is_complete=is_complete,
    )


@pytest.fixture(autouse=True)
def _clear_pending_telegram_injections() -> Iterator[None]:
    clear_pending_telegram_injections()
    turn_text._live.clear()
    for task in message_routing._draft_expiry_tasks.values():
        task.cancel()
    message_routing._draft_expiry_tasks.clear()
    message_routing._active_drafts.clear()
    yield
    clear_pending_telegram_injections()
    for task in message_routing._draft_expiry_tasks.values():
        task.cancel()
    message_routing._draft_expiry_tasks.clear()
    message_routing._active_drafts.clear()


@pytest.fixture
def bot() -> MagicMock:
    return MagicMock()


@pytest.fixture
def mock_deps():
    with (
        patch("ccgram.handlers.messaging_pipeline.message_routing.session_query") as sq,
        patch(
            "ccgram.handlers.messaging_pipeline.message_routing.enqueue_content_message",
            new_callable=AsyncMock,
        ) as eq,
        patch(
            "ccgram.handlers.messaging_pipeline.message_routing.get_message_queue"
        ) as gmq,
        patch(
            "ccgram.handlers.messaging_pipeline.message_routing.handle_interactive_ui",
            new=AsyncMock(return_value=False),
        ) as hui,
        patch(
            "ccgram.handlers.messaging_pipeline.message_routing.set_interactive_mode"
        ) as sim,
        patch(
            "ccgram.handlers.messaging_pipeline.message_routing.clear_interactive_mode"
        ) as cim,
        patch(
            "ccgram.handlers.messaging_pipeline.message_routing.clear_interactive_msg",
            new_callable=AsyncMock,
        ) as cmsg,
        patch(
            "ccgram.handlers.messaging_pipeline.message_routing.get_interactive_msg_id",
            return_value=None,
        ) as gimid,
        patch(
            "ccgram.handlers.messaging_pipeline.message_routing.build_response_parts",
            return_value=["parts"],
        ) as brp,
        patch(
            "ccgram.handlers.messaging_pipeline.message_routing.user_preferences"
        ) as up,
    ):
        sq.find_users_for_session.return_value = [(100, "@5", 42, -100)]
        sq.resolve_session_for_window = AsyncMock(return_value=None)
        gmq.return_value = None
        yield {
            "sq": sq,
            "eq": eq,
            "gmq": gmq,
            "hui": hui,
            "sim": sim,
            "cim": cim,
            "cmsg": cmsg,
            "gimid": gimid,
            "brp": brp,
            "up": up,
        }


async def test_no_active_users_returns_early(bot, mock_deps):
    mock_deps["sq"].find_users_for_session.return_value = []
    await handle_new_message(_make_msg(), bot)
    mock_deps["eq"].assert_not_called()


async def test_short_thinking_is_dropped(bot, mock_deps):
    await handle_new_message(_make_msg(text="hm", content_type="thinking"), bot)
    mock_deps["eq"].assert_not_called()


async def test_long_thinking_is_kept(bot, mock_deps):
    await handle_new_message(_make_msg(text="x" * 50, content_type="thinking"), bot)
    mock_deps["eq"].assert_called_once()


async def test_interactive_tool_use_handled_skips_enqueue(bot, mock_deps):
    mock_deps["hui"].return_value = True
    await handle_new_message(
        _make_msg(
            text="?",
            content_type="tool_use",
            tool_name="AskUserQuestion",
            tool_use_id="t1",
        ),
        bot,
    )
    mock_deps["sim"].assert_called_once_with(100, "@5", 42, chat_id=-100)
    mock_deps["hui"].assert_called_once()
    mock_deps["eq"].assert_not_called()


async def test_interactive_tool_use_unhandled_falls_through(bot, mock_deps):
    mock_deps["hui"].return_value = False
    await handle_new_message(
        _make_msg(
            text="?",
            content_type="tool_use",
            tool_name="AskUserQuestion",
            tool_use_id="t1",
        ),
        bot,
    )
    mock_deps["cim"].assert_called_once()
    mock_deps["eq"].assert_called_once()


async def test_pending_interactive_msg_is_cleared(bot, mock_deps):
    mock_deps["gimid"].return_value = 999
    await handle_new_message(_make_msg(text="reply"), bot)
    mock_deps["cmsg"].assert_called_once()
    mock_deps["eq"].assert_called_once()


async def test_complete_message_enqueues_content(bot, mock_deps):
    await handle_new_message(_make_msg(text="done", is_complete=True), bot)
    mock_deps["eq"].assert_called_once()
    kwargs = mock_deps["eq"].call_args.kwargs
    assert kwargs["user_id"] == 100
    assert kwargs["window_id"] == "@5"
    assert kwargs["thread_id"] == 42
    assert kwargs["chat_id"] == -100


async def test_incomplete_assistant_text_updates_and_finalizes_draft(bot, mock_deps):
    draft = MagicMock(mode="streaming")
    draft.start = AsyncMock(return_value=None)
    draft.replace = AsyncMock()
    draft.abort = AsyncMock()
    with patch(
        "ccgram.handlers.messaging_pipeline.message_routing.DraftStream",
        return_value=draft,
    ) as draft_class:
        await handle_new_message(_make_msg(text="first", is_complete=False), bot)
        await handle_new_message(_make_msg(text="second", is_complete=False), bot)
        await handle_new_message(_make_msg(text="final", is_complete=True), bot)

    draft_class.assert_called_once_with(
        bot,
        -100,
        message_thread_id=42,
    )
    draft.start.assert_awaited_once_with("first")
    draft.replace.assert_awaited_once_with("second")
    draft.abort.assert_awaited_once()
    mock_deps["eq"].assert_called_once()


@pytest.mark.parametrize("mode", ["streaming", "legacy"])
async def test_stalled_draft_is_expired(bot, mock_deps, monkeypatch, mode):
    monkeypatch.setattr(message_routing, "_DRAFT_TTL_SECONDS", 0.01)
    draft = MagicMock(mode=mode)
    draft.start = AsyncMock(return_value=None)
    draft.abort = AsyncMock()
    with patch(
        "ccgram.handlers.messaging_pipeline.message_routing.DraftStream",
        return_value=draft,
    ):
        await handle_new_message(_make_msg(text="partial", is_complete=False), bot)
        await asyncio.sleep(0.02)

    assert message_routing._active_drafts == {}
    draft.abort.assert_awaited_once()


async def test_long_final_message_falls_back_to_paginated_delivery(bot, mock_deps):
    draft = MagicMock(mode="streaming")
    draft.start = AsyncMock(return_value=None)
    draft.abort = AsyncMock()
    with patch(
        "ccgram.handlers.messaging_pipeline.message_routing.DraftStream",
        return_value=draft,
    ):
        await handle_new_message(_make_msg(text="partial", is_complete=False), bot)
        await handle_new_message(_make_msg(text="x" * 4097, is_complete=True), bot)

    draft.abort.assert_awaited_once()
    mock_deps["eq"].assert_awaited_once()
    mock_deps["brp"].assert_called_with("x" * 4097, True, "text", "assistant")


async def test_incomplete_user_message_is_not_streamed(bot, mock_deps):
    await handle_new_message(
        _make_msg(text="partial", role="user", is_complete=False), bot
    )
    mock_deps["eq"].assert_not_called()


async def test_matching_telegram_user_message_is_suppressed(bot, mock_deps):
    remember_telegram_injection(100, "@5", 42, "hello", -100)

    await handle_new_message(_make_msg(text="hello", role="user"), bot)

    mock_deps["eq"].assert_not_called()


async def test_terminal_user_message_is_relayed(bot, mock_deps):
    await handle_new_message(_make_msg(text="hello", role="user"), bot)

    mock_deps["eq"].assert_called_once()


async def test_telegram_echo_is_suppressed_only_for_its_origin_topic(bot, mock_deps):
    mock_deps["sq"].find_users_for_session.return_value = [
        (100, "@5", 42, -100),
        (200, "@5", 43, -200),
    ]
    remember_telegram_injection(100, "@5", 42, "hello", -100)

    await handle_new_message(_make_msg(text="hello", role="user"), bot)

    mock_deps["eq"].assert_awaited_once()
    assert mock_deps["eq"].call_args.kwargs["user_id"] == 200


async def test_commentary_is_marked_and_the_answer_is_not(bot, mock_deps):
    await handle_new_message(_make_msg(text="checking", phase="commentary"), bot)
    await handle_new_message(_make_msg(text="done"), bot)
    flags = [call.kwargs["is_comment"] for call in mock_deps["eq"].await_args_list]
    assert flags == [True, False]


async def test_a_queued_prompt_is_not_shown_but_its_reply_is(bot, mock_deps):
    await handle_new_message(_make_msg(content_type="tool_use", text="bash"), bot)
    mock_deps["eq"].reset_mock()
    await handle_new_message(
        _make_msg(text="how is it going?", role="user", phase="queued"), bot
    )
    mock_deps["eq"].assert_not_awaited()
    await handle_new_message(_make_msg(text="halfway", phase="commentary"), bot)
    assert mock_deps["eq"].await_args.kwargs["is_comment"] is False


@pytest.mark.parametrize("ephemeral", [True, False])
async def test_the_comment_before_a_question_is_sent_once(bot, mock_deps, ephemeral):
    await handle_new_message(_make_msg(text="two ways", phase="commentary"), bot)
    mock_deps["eq"].reset_mock()
    mock_deps["hui"].return_value = True
    mock_deps["brp"].side_effect = lambda text, *_: [text]
    with patch.object(message_routing, "is_ephemeral_tools", return_value=ephemeral):
        await handle_new_message(
            _make_msg(
                content_type="tool_use", tool_name="AskUserQuestion", text="which?"
            ),
            bot,
        )
    sent = [call.kwargs["parts"] for call in mock_deps["eq"].await_args_list]
    assert sent == ([["two ways"]] if ephemeral else [])


async def test_a_notice_opens_a_turn_and_its_reply_is_a_report(bot, mock_deps):
    notice = _make_msg(text="update", role="user", phase="notice")
    module = "ccgram.handlers.messaging_pipeline.message_routing"
    with (
        patch(f"{module}.live_card") as card,
        patch(f"{module}.close_reports") as close,
        patch(f"{module}.is_ephemeral_tools", return_value=True) as ephemeral,
        patch(f"{module}.get_background_work", return_value=["task"]) as running,
    ):
        await handle_new_message(notice, bot)
        mock_deps["eq"].assert_not_awaited()
        card.begin.assert_called_once()
        close.assert_not_called()

        async def reply_is_report() -> bool:
            await handle_new_message(notice, bot)
            await handle_new_message(_make_msg(text="Still waiting."), bot)
            return mock_deps["eq"].await_args.kwargs["is_report"]

        assert await reply_is_report() is True
        running.return_value = []
        assert await reply_is_report() is False
        running.return_value = ["task"]
        ephemeral.return_value = False
        assert await reply_is_report() is False
        close.assert_not_called()

        await handle_new_message(_make_msg(text="hello", role="user"), bot)
        close.assert_called_once()
