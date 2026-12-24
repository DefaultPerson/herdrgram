"""Handlers that save files sent in Telegram for the agent.

Saves uploaded files to `.ccgram-uploads/` in the session's cwd, then sends the
agent a natural-language message with the relative path.

Key handlers:
  - handle_photo_message: handles filters.PHOTO
  - handle_document_message: handles filters.Document.ALL
  - handle_media_message: handles filters.AUDIO, VIDEO and VIDEO_NOTE
"""

from __future__ import annotations

from typing import TYPE_CHECKING
import contextlib
import mimetypes
import structlog
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from telegram import Message, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from ..config import config
from ..telegram_client import PTBTelegramClient
from ..telegram_request import retry_download
from ..window_query import view_window
from .telegram_origin import send_telegram_to_window
from ..thread_router import thread_router
from .callback_helpers import get_thread_id
from .messaging_pipeline.message_sender import ack_reaction, safe_reply

if TYPE_CHECKING:
    from telegram.ext import ContextTypes

logger = structlog.get_logger()

_UPLOAD_DIR = ".ccgram-uploads"

_MAX_FILENAME_BYTES = 200

# The Bot API gives bots no larger files (getFile).
_MAX_FILE_SIZE = 20 * 1024 * 1024

_FILENAME_PUNCT = frozenset("._-")

# Control characters to strip from captions (keep \n and \t)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_MAX_CAPTION_LEN = 500


def _keep_filename_char(char: str) -> bool:
    """Whether a character may appear in a saved filename.

    Letters and digits of any script, the marks that attach to them, and `._-`.
    A rule written as ASCII letters replaces every character of a name in
    another script, so a Cyrillic or Japanese name arrives as a row of
    underscores and two different names collide. Marks are kept alongside
    letters because Thai and Devanagari write their vowels as marks, and
    dropping those cuts holes in the middle of a word.
    """
    return (
        char in _FILENAME_PUNCT
        or char.isalnum()
        or unicodedata.category(char).startswith("M")
    )


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate text to a UTF-8 byte limit without splitting a character."""
    return text.encode()[:max_bytes].decode(errors="ignore")


def _sanitize_filename(name: str) -> str:
    """Sanitize a filename: keep letters, digits, marks and ._-, reject path traversal."""
    name = Path(name).name
    # macOS reports decomposed names. Composing first keeps a mark attached to
    # its letter rather than leaving it to be handled on its own.
    name = unicodedata.normalize("NFC", name)
    name = "".join(char if _keep_filename_char(char) else "_" for char in name)
    if not name.strip("."):
        name = "unnamed"
    if len(name.encode()) > _MAX_FILENAME_BYTES:
        suffix = Path(name).suffix
        if len(suffix.encode()) >= _MAX_FILENAME_BYTES:
            suffix = _truncate_utf8(suffix, 10)
        stem_bytes = _MAX_FILENAME_BYTES - len(suffix.encode())
        name = _truncate_utf8(Path(name).stem, stem_bytes) + suffix
    return name or "unnamed"


def _sanitize_caption(text: str) -> str:
    """Strip control characters, collapse newlines to spaces, and limit length."""
    cleaned = _CONTROL_CHAR_RE.sub("", text)
    # Replace newlines with spaces to prevent tmux keystroke splitting
    cleaned = cleaned.replace("\n", " ").replace("\r", " ")
    return cleaned[:_MAX_CAPTION_LEN]


def _validate_dest_path(dest: Path, upload_path: Path) -> bool:
    """Ensure dest resolves within upload_path (path traversal guard)."""
    try:
        dest.resolve().relative_to(upload_path.resolve())
        return True
    except (ValueError, OSError):  # fmt: skip
        return False


def _unique_dest(dest: Path) -> Path:
    """Return a unique path by appending _1, _2, etc. if dest already exists."""
    if not dest.exists() and not dest.is_symlink():
        return dest
    stem = dest.stem
    suffix = dest.suffix
    parent = dest.parent
    for i in range(1, 100):
        candidate = parent / f"{stem}_{i}{suffix}"
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
    # Fallback: use timestamp
    ts = datetime.now(tz=timezone.utc).strftime("%H%M%S%f")
    return parent / f"{stem}_{ts}{suffix}"


def _generate_filename(kind: str, file_unique_id: str, extension: str) -> str:
    """Name a file that came without one: <kind>_YYYYMMDD_HHMMSS_<8chars><ext>."""
    timestamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"{kind}_{timestamp}_{file_unique_id[:8]}{extension}"


def _generate_photo_filename(file_unique_id: str) -> str:
    return _generate_filename("photo", file_unique_id, ".jpg")


def _too_large(size_label: str, size: int) -> str:
    return (
        f"\u274c {size_label} too large ({size / (1024 * 1024):.1f} MB). "
        f"Telegram gives bots files up to {_MAX_FILE_SIZE // (1024 * 1024)} MB."
    )


def _resolve_upload_dir(
    user_id: int, thread_id: int | None, chat_id: int | None = None
) -> tuple[str | None, Path | None, str | None]:
    """Resolve window_id and upload directory for a thread.

    Returns (window_id, upload_path, error_message).
    """
    window_id = thread_router.resolve_window_for_thread(user_id, thread_id, chat_id)
    if not window_id:
        return None, None, "No session bound to this topic."

    view = view_window(window_id)
    if view is None or not view.cwd:
        return window_id, None, "Session has no working directory."

    upload_path = Path(view.cwd) / _UPLOAD_DIR
    return window_id, upload_path, None


async def _download_and_save(
    message: Message,
    upload_path: Path,
    filename: str,
    file_id: str,
    file_size: int | None,
    size_label: str,
) -> str | None:
    """Download a Telegram file and save it to the upload directory.

    Returns the final filename on success, or None on failure (error already
    replied to the user).
    """
    # Pre-download size check
    if file_size is not None and file_size > _MAX_FILE_SIZE:
        await safe_reply(message, _too_large(size_label, file_size))
        return None

    async def fetch(target: Path) -> None:
        file = await message.get_bot().get_file(file_id)
        await file.download_to_drive(target)

    try:
        upload_path.mkdir(parents=True, exist_ok=True)
        # Reject symlinked upload dir (could redirect uploads outside cwd)
        if upload_path.is_symlink():
            logger.error("Upload dir is a symlink: %s", upload_path)
            await safe_reply(message, "\u274c Upload directory is invalid.")
            return None
        dest = upload_path / filename
        if not _validate_dest_path(dest, upload_path):
            logger.error("Path traversal attempt blocked: %s", filename)
            await safe_reply(message, "\u274c Invalid filename.")
            return None
        # The agent must never find a partial file, so it is moved into place whole.
        with TemporaryDirectory(prefix=".download-", dir=upload_path) as staging:
            staged = Path(staging) / "file"
            await retry_download(lambda: fetch(staged))
            # Post-download size check (file_size can be None from Telegram API)
            actual_size = staged.stat().st_size
            if actual_size > _MAX_FILE_SIZE:
                await safe_reply(message, _too_large(size_label, actual_size))
                return None
            # Chosen only now: another upload may have taken the name meanwhile.
            dest = _unique_dest(dest)
            staged.rename(dest)
    except (OSError, TelegramError) as e:
        logger.error("Failed to save %s: %s", size_label.lower(), e)
        await safe_reply(message, "\u274c Failed to save file.")
        return None

    return dest.name


async def _upload_and_notify(
    message: Message,
    user_id: int,
    thread_id: int | None,
    filename: str,
    file_id: str,
    file_size: int | None,
    size_label: str,
    claude_msg_tpl: str,
    success_emoji: str,
) -> None:
    """Shared upload flow: resolve dir, download, notify Claude, reply to user."""
    window_id, upload_path, error = _resolve_upload_dir(
        user_id, thread_id, message.chat.id
    )
    if error or not window_id or not upload_path:
        await safe_reply(message, f"\u274c {error}")
        return

    # Best effort: a network error here must not drop the upload.
    with contextlib.suppress(TelegramError):
        await message.chat.send_action(ChatAction.TYPING)

    saved_name = await _download_and_save(
        message, upload_path, filename, file_id, file_size, size_label
    )
    if not saved_name:
        return

    rel_path = f"{_UPLOAD_DIR}/{saved_name}"
    caption = message.caption or ""
    claude_msg = claude_msg_tpl.format(name=saved_name, path=rel_path)
    if caption:
        claude_msg += f"\n\nUser note: {_sanitize_caption(caption)}"

    success, err = await send_telegram_to_window(
        user_id, window_id, message.message_thread_id, claude_msg, message.chat.id
    )
    if success:
        await ack_reaction(
            PTBTelegramClient(message.get_bot()), message.chat.id, message.message_id
        )
        await safe_reply(message, f"{success_emoji} Uploaded `{rel_path}`")
    else:
        await safe_reply(
            message, f"\u274c File saved but failed to notify Claude: {err}"
        )


async def handle_photo_message(
    update: Update, _context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle photo uploads: save to .ccgram-uploads/ and notify Claude."""
    user = update.effective_user
    message = update.message
    if not user or not message or not message.photo:
        return
    if not config.is_user_allowed(user.id):
        await safe_reply(message, "You are not authorized to use this bot.")
        return

    photo = message.photo[-1]
    await _upload_and_notify(
        message,
        user.id,
        get_thread_id(update),
        _generate_photo_filename(photo.file_unique_id),
        photo.file_id,
        photo.file_size,
        "Photo",
        "I've uploaded an image to {path} — please take a look.",
        "\U0001f4f7",
    )


async def handle_document_message(
    update: Update, _context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle document uploads: save to .ccgram-uploads/ and notify Claude."""
    user = update.effective_user
    message = update.message
    if not user or not message or not message.document:
        return
    if not config.is_user_allowed(user.id):
        await safe_reply(message, "You are not authorized to use this bot.")
        return

    doc = message.document
    await _upload_and_notify(
        message,
        user.id,
        get_thread_id(update),
        _sanitize_filename(doc.file_name or "document"),
        doc.file_id,
        doc.file_size,
        "File",
        "I've uploaded {name} to {path}",
        "\U0001f4ce",
    )


async def handle_media_message(
    update: Update, _context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle audio, video and video notes: save them the way documents are."""
    user = update.effective_user
    message = update.message
    if not user or not message:
        return
    media = message.audio or message.video or message.video_note
    if not media:
        return
    if not config.is_user_allowed(user.id):
        await safe_reply(message, "You are not authorized to use this bot.")
        return

    kind, emoji = ("audio", "\U0001f3b5") if message.audio else ("video", "\U0001f3ac")
    # A video note has neither a name nor a type.
    name = getattr(media, "file_name", None)
    extension = mimetypes.guess_extension(getattr(media, "mime_type", None) or "")
    await _upload_and_notify(
        message,
        user.id,
        get_thread_id(update),
        _sanitize_filename(name)
        if name
        else _generate_filename(
            kind,
            media.file_unique_id,
            extension or (".mp3" if message.audio else ".mp4"),
        ),
        media.file_id,
        media.file_size,
        kind.capitalize(),
        "I've uploaded {name} to {path}",
        emoji,
    )
