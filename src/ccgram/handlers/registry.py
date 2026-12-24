"""Central handler registration for the Telegram bot Application.

Owns the command/message/callback/inline handler registration that used
to live inline in ``bot.py``. ``register_all()`` is the single entry
point; ``bot.py`` is a factory + lifecycle hooks only.

Every handler called below lives in a feature subpackage under
``handlers/`` — this module only assembles them in the order PTB
requires.
"""

from dataclasses import dataclass
from typing import TypeAlias

import structlog
from telegram import Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    InlineQueryHandler,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.ext._utils.types import HandlerCallback

from ..config import config
from .callback_registry import dispatch as _dispatch_callback
from .callback_registry import load_handlers as _load_callback_handlers
from .agent_command import agent_command
from .cleanup import close_command, kill_command, rollback_command, unbind_command
from .command_history import recall_command
from .commands import (
    commands_command,
    forward_command_handler,
    toolbar_command,
)
from .file_handler import (
    handle_document_message,
    handle_media_message,
    handle_photo_message,
)
from .inline import inline_query_handler, unsupported_content_handler
from .live import live_command, panes_command, screenshot_command
from .messaging_pipeline import toolcalls_command, verbose_command
from .last_reply import last_command
from .recovery import restore_command, resume_command
from .recovery.history import history_command
from .send import send_command
from .sessions_dashboard import sessions_command
from .show_command import show_command
from .split_command import split_command
from .sync_command import sync_command
from .text.text_handler import text_handler
from .topics import new_command
from .topics.session_board import board_command, drop_pin_notice
from .topics.topic_lifecycle import topic_closed_handler, topic_edited_handler
from .upgrade import upgrade_command
from .voice import handle_voice_message

HandlerFn: TypeAlias = HandlerCallback

logger = structlog.get_logger()


async def _log_command_update(update: Update, _context: object) -> None:
    """Log command ingress without arguments so live delivery is observable."""
    message = update.effective_message
    if message is None:
        return
    text = message.text or ""
    command = text.split(maxsplit=1)[0] if text else ""
    logger.info(
        "Telegram command received",
        command=command,
        chat_id=message.chat.id,
        thread_id=message.message_thread_id,
        update_id=update.update_id,
    )


IGNORED_THREAD_GROUP: int = -10
"""Handler group of the ignored-thread gate: before command tracing (-1)."""


def _update_thread_id(update: Update) -> int | None:
    """Thread the update belongs to, or None (no message, General, inaccessible)."""
    message = update.effective_message
    return getattr(message, "message_thread_id", None) if message else None


async def _drop_ignored_thread_update(update: Update, _context: object) -> None:
    """Stop dispatch for any update from a thread in CCGRAM_IGNORED_THREAD_IDS.

    Registered in an early group, so the stop reaches every later handler:
    text, commands, callbacks, topic lifecycle events and media alike.
    """
    thread_id = _update_thread_id(update)
    if thread_id is not None and thread_id in config.ignored_thread_ids:
        logger.debug("Dropping update from ignored thread", thread_id=thread_id)
        raise ApplicationHandlerStop


@dataclass(frozen=True)
class CommandSpec:
    """Specification for a single PTB CommandHandler registration."""

    name: str
    handler: HandlerFn


def register_all(
    application: Application,
    group_filter: filters.BaseFilter,
) -> None:
    """Register every command, callback, message and inline-query handler.

    Order is significant: PTB dispatches the first matching handler, so
    explicit CommandHandlers must precede the COMMAND-fallback
    MessageHandler, which must precede the TEXT MessageHandler.
    """
    if config.ignored_thread_ids:
        application.add_handler(
            TypeHandler(Update, _drop_ignored_thread_update),
            group=IGNORED_THREAD_GROUP,
        )

    command_specs: list[CommandSpec] = [
        CommandSpec("start", new_command),
        CommandSpec("history", history_command),
        CommandSpec("commands", commands_command),
        CommandSpec("sessions", sessions_command),
        CommandSpec("board", board_command),
        CommandSpec("resume", resume_command),
        CommandSpec("unbind", unbind_command),
        CommandSpec("close", close_command),
        CommandSpec("kill", kill_command),
        CommandSpec("rollback", rollback_command),
        CommandSpec("upgrade", upgrade_command),
        CommandSpec("recall", recall_command),
        CommandSpec("screenshot", screenshot_command),
        CommandSpec("live", live_command),
        CommandSpec("panes", panes_command),
        CommandSpec("show", show_command),
        CommandSpec("split", split_command),
        CommandSpec("sync", sync_command),
        CommandSpec("toolbar", toolbar_command),
        CommandSpec("send", send_command),
        CommandSpec("verbose", verbose_command),
        CommandSpec("toolcalls", toolcalls_command),
        CommandSpec("restore", restore_command),
        CommandSpec("last", last_command),
        CommandSpec("agent", agent_command),
        CommandSpec("provider", agent_command),  # alias
    ]

    for spec in command_specs:
        application.add_handler(
            CommandHandler(spec.name, spec.handler, filters=group_filter)
        )

    application.add_handler(
        MessageHandler(filters.COMMAND & group_filter, _log_command_update), group=-1
    )

    _load_callback_handlers()
    application.add_handler(CallbackQueryHandler(_dispatch_callback))

    application.add_handler(
        MessageHandler(
            filters.StatusUpdate.FORUM_TOPIC_CLOSED & group_filter,
            topic_closed_handler,
        )
    )
    application.add_handler(
        MessageHandler(
            filters.StatusUpdate.FORUM_TOPIC_EDITED & group_filter,
            topic_edited_handler,
        )
    )
    application.add_handler(
        MessageHandler(
            filters.StatusUpdate.PINNED_MESSAGE & group_filter, drop_pin_notice
        )
    )
    application.add_handler(
        MessageHandler(filters.COMMAND & group_filter, forward_command_handler)
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND & group_filter, text_handler)
    )
    application.add_handler(
        MessageHandler(filters.PHOTO & group_filter, handle_photo_message)
    )
    application.add_handler(
        MessageHandler(filters.Document.ALL & group_filter, handle_document_message)
    )
    application.add_handler(
        MessageHandler(
            (filters.AUDIO | filters.VIDEO | filters.VIDEO_NOTE) & group_filter,
            handle_media_message,
        )
    )
    # Updates are handled one at a time and a transcription takes as long as the
    # recording, so this one must not hold up every other topic.
    application.add_handler(
        MessageHandler(filters.VOICE & group_filter, handle_voice_message, block=False)
    )
    application.add_handler(
        MessageHandler(
            ~filters.COMMAND
            & ~filters.TEXT
            & ~filters.PHOTO
            & ~filters.Document.ALL
            & ~filters.AUDIO
            & ~filters.VIDEO
            & ~filters.VIDEO_NOTE
            & ~filters.VOICE
            & ~filters.StatusUpdate.ALL
            & group_filter,
            unsupported_content_handler,
        )
    )

    application.add_handler(InlineQueryHandler(inline_query_handler))


COMMAND_NAMES: tuple[str, ...] = (
    "start",
    "history",
    "commands",
    "sessions",
    "board",
    "resume",
    "unbind",
    "close",
    "kill",
    "rollback",
    "upgrade",
    "recall",
    "screenshot",
    "live",
    "panes",
    "show",
    "split",
    "sync",
    "toolbar",
    "send",
    "verbose",
    "toolcalls",
    "restore",
    "last",
    "agent",
    "provider",
)
"""Sentinel for tests: the exact command names register_all installs, in order."""
