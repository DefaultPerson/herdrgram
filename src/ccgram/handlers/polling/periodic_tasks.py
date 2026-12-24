"""Periodic task orchestration for the polling subsystem.

Orchestrates time-gated tasks within the poll loop: topic lifecycle management,
live view ticking, and state pruning.

Key components:
  - run_periodic_tasks: time-gated live view tick and topic check
  - run_lifecycle_tasks: per-tick autoclose and unbound window management
"""

import time
from typing import TYPE_CHECKING

import structlog

from ...config import config
from ...session import session_manager
from ...telegram_client import TelegramClient
from ...utils import log_throttle_sweep
from ..live.live_view import tick_live_views
from ..topics.session_board import note_outage, refresh_boards
from ..topics.topic_announce import reconcile_announcements
from ..topics.waiting_alerts import refresh_waiting_alerts
from ..topics.topic_lifecycle import (
    check_autoclose_timers,
    check_unbound_window_ttl,
    probe_topic_existence,
    prune_stale_state,
)

if TYPE_CHECKING:
    from ...multiplexer.base import WindowRef as TmuxWindow

logger = structlog.get_logger()

# ── Timing constants ──────────────────────────────────────────────────────

TOPIC_CHECK_INTERVAL = 60.0  # seconds
# A shorter silence is a missed answer, not an outage.
OUTAGE_NOTICE_SECONDS = 30.0
# When the multiplexer stopped answering, None while it does.
_down_since: float | None = None


# ── Orchestration ──────────────────────────────────────────────────────────


async def run_periodic_tasks(
    client: TelegramClient,
    all_windows: list["TmuxWindow"],
    timers: dict[str, float],
) -> None:
    """Run time-gated periodic tasks (topic check, live view).

    Every tick first folds superseded window ids, before the bound windows are
    looked up: an agent that names its session after its topic was bound
    (Codex, on its first prompt) would otherwise read as a dead window for the
    cycle until the session monitor migrates the binding.
    """
    _end_outage()
    session_manager.reconcile_window_aliases(all_windows)
    now = time.monotonic()

    if now - timers["live_view"] >= config.live_view_interval:
        timers["live_view"] = now
        await tick_live_views(client)

    if now - timers["topic_check"] >= TOPIC_CHECK_INTERVAL:
        timers["topic_check"] = now
        await prune_stale_state(all_windows)
        await probe_topic_existence(client)
        log_throttle_sweep()


async def run_lifecycle_tasks(
    client: TelegramClient, all_windows: list["TmuxWindow"]
) -> None:
    """Run per-tick lifecycle tasks (autoclose timers, unbound window TTL).

    ``all_windows`` is the confirmed complete listing — the caller skips the
    tick when the backend could not answer — so an unanswered topic offer whose
    window is absent from it really is gone, not merely unreported.
    """
    await check_autoclose_timers(client)
    await check_unbound_window_ttl(all_windows)
    await reconcile_announcements(client, all_windows)
    await refresh_boards(client, all_windows)
    await refresh_waiting_alerts(client, all_windows)


async def run_outage_tasks(client: TelegramClient) -> None:
    """Handle a poll the multiplexer did not answer, instead of the tasks above."""
    global _down_since
    if _down_since is None:
        _down_since = time.monotonic()
        logger.warning("Window listing unavailable; status polling paused")
    seconds = time.monotonic() - _down_since
    if seconds >= OUTAGE_NOTICE_SECONDS:
        await note_outage(client, seconds)


def _end_outage() -> None:
    global _down_since
    if _down_since is not None:
        logger.info(
            "Window listing is back after %.0fs", time.monotonic() - _down_since
        )
        _down_since = None
