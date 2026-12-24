from unittest.mock import MagicMock

import pytest
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    InlineQueryHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from ccgram.handlers.registry import (
    COMMAND_NAMES,
    CommandSpec,
    _log_command_update,
    register_all,
)
from ccgram.handlers.voice import handle_voice_message


def _stub_handler():
    return MagicMock()


def _make_app():
    app = MagicMock()
    app.add_handler = MagicMock()
    return app


def test_command_spec_is_frozen():
    spec = CommandSpec("foo", _stub_handler())
    with pytest.raises(AttributeError):
        spec.name = "bar"  # type: ignore[misc]


def test_register_all_installs_expected_command_names():
    app = _make_app()
    register_all(app, filters.ALL)

    command_names: list[str] = []
    for call in app.add_handler.call_args_list:
        handler = call.args[0]
        if isinstance(handler, CommandHandler):
            command_names.extend(sorted(handler.commands))

    assert set(command_names) == set(COMMAND_NAMES)
    assert len(command_names) == len(COMMAND_NAMES)


def test_register_all_registers_all_handler_kinds():
    app = _make_app()
    register_all(app, filters.ALL)

    by_kind: dict[type, int] = {}
    for call in app.add_handler.call_args_list:
        handler = call.args[0]
        by_kind[type(handler)] = by_kind.get(type(handler), 0) + 1

    assert by_kind.get(CommandHandler) == len(COMMAND_NAMES)
    assert by_kind.get(CallbackQueryHandler) == 1
    assert by_kind.get(InlineQueryHandler) == 1
    # 11 MessageHandlers: command trace, FORUM_TOPIC_CLOSED, FORUM_TOPIC_EDITED,
    # PINNED_MESSAGE, COMMAND fallback, TEXT, PHOTO, Document.ALL, audio and
    # video, VOICE, catch-all unsupported.
    assert by_kind.get(MessageHandler) == 11


def test_only_the_voice_handler_runs_beside_other_updates():
    """A transcription takes as long as the recording; the rest must stay in order."""
    app = _make_app()
    register_all(app, filters.ALL)

    background = [
        call.args[0].callback
        for call in app.add_handler.call_args_list
        if call.args[0].block is False
    ]
    assert background == [handle_voice_message]


async def test_command_trace_logs_general_topic_without_arguments():
    update = MagicMock()
    update.effective_message.text = "/sync secret-argument"
    update.effective_message.chat.id = -100123
    update.effective_message.message_thread_id = None
    update.update_id = 42

    with pytest.MonkeyPatch.context() as monkeypatch:
        mock_logger = MagicMock()
        monkeypatch.setattr("ccgram.handlers.registry.logger", mock_logger)
        await _log_command_update(update, MagicMock())

    mock_logger.info.assert_called_once_with(
        "Telegram command received",
        command="/sync",
        chat_id=-100123,
        thread_id=None,
        update_id=42,
    )


def test_register_all_command_handlers_precede_message_command_fallback():
    """CommandHandlers must be registered before the COMMAND-fallback MessageHandler.

    PTB dispatches the first matching handler — if the COMMAND fallback came
    first, /history would never reach history_command.
    """
    app = _make_app()
    register_all(app, filters.ALL)

    last_command_idx = -1
    first_message_idx = -1
    for idx, call in enumerate(app.add_handler.call_args_list):
        handler = call.args[0]
        if isinstance(handler, CommandHandler):
            last_command_idx = idx
        elif isinstance(handler, MessageHandler) and first_message_idx == -1:
            first_message_idx = idx

    assert last_command_idx >= 0 and first_message_idx >= 0
    assert last_command_idx < first_message_idx


# --- Ignored-thread gate (CCGRAM_IGNORED_THREAD_IDS) ---


def _message_update(thread_id: int | None):
    update = MagicMock()
    update.effective_message = MagicMock()
    update.effective_message.message_thread_id = thread_id
    return update


def test_no_gate_registered_when_nothing_is_ignored(monkeypatch):
    """Upstream parity: an empty set adds no handler at all."""
    from ccgram.handlers import registry

    monkeypatch.setattr(registry.config, "ignored_thread_ids", frozenset())
    app = _make_app()
    register_all(app, filters.ALL)

    assert not any(
        isinstance(call.args[0], TypeHandler) for call in app.add_handler.call_args_list
    )


def test_gate_registered_first_in_early_group(monkeypatch):
    from ccgram.handlers import registry

    monkeypatch.setattr(registry.config, "ignored_thread_ids", frozenset({636135}))
    app = _make_app()
    register_all(app, filters.ALL)

    first = app.add_handler.call_args_list[0]
    assert isinstance(first.args[0], TypeHandler)
    assert first.kwargs["group"] == registry.IGNORED_THREAD_GROUP
    assert registry.IGNORED_THREAD_GROUP < -1  # before command tracing


async def test_gate_stops_dispatch_for_ignored_thread(monkeypatch):
    from ccgram.handlers import registry

    monkeypatch.setattr(registry.config, "ignored_thread_ids", frozenset({636135}))
    with pytest.raises(ApplicationHandlerStop):
        await registry._drop_ignored_thread_update(_message_update(636135), None)


@pytest.mark.parametrize("thread_id", [None, 1, 42])
async def test_gate_lets_other_updates_through(monkeypatch, thread_id):
    from ccgram.handlers import registry

    monkeypatch.setattr(registry.config, "ignored_thread_ids", frozenset({636135}))
    await registry._drop_ignored_thread_update(_message_update(thread_id), None)


async def test_gate_ignores_updates_without_a_message(monkeypatch):
    """Inline queries and inaccessible callback messages carry no thread."""
    from ccgram.handlers import registry

    monkeypatch.setattr(registry.config, "ignored_thread_ids", frozenset({636135}))
    update = MagicMock()
    update.effective_message = None
    await registry._drop_ignored_thread_update(update, None)
