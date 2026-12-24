"""Which texts of a turn are answers and which only narrate it."""

import pytest

from ccgram.handlers.messaging_pipeline import turn_text
from ccgram.handlers.messaging_pipeline.turn_text import (
    MAX_COMMENT,
    TurnText,
    conversation,
    live_turn,
)
from ccgram.providers.base import PHASE_COMMENTARY, PHASE_NOTICE, PHASE_QUEUED


def _read(turn: TurnText, kind: str, text: str = "x", **kwargs) -> bool:
    return turn.is_progress(
        role=kwargs.get("role", "assistant"),
        content_type=kind,
        phase=kwargs.get("phase"),
        text=text,
    )


@pytest.mark.parametrize("phase", [None, "final_answer"])
def test_an_answer_is_never_progress(phase: str | None) -> None:
    assert _read(TurnText(), "text", phase=phase) is False


def test_short_commentary_is_progress_and_long_is_an_answer() -> None:
    turn = TurnText()
    assert _read(turn, "text", "a" * MAX_COMMENT, phase=PHASE_COMMENTARY) is True
    assert _read(turn, "text", "a" * (MAX_COMMENT + 1), phase=PHASE_COMMENTARY) is False


@pytest.mark.parametrize("phase", [None, PHASE_QUEUED])
def test_the_reply_to_a_prompt_sent_mid_turn_is_an_answer(phase: str | None) -> None:
    turn = TurnText()
    _read(turn, "tool_use")
    _read(turn, "text", "is it done?", role="user", phase=phase)
    _read(turn, "tool_result")
    assert _read(turn, "text", "almost", phase=PHASE_COMMENTARY) is False
    assert _read(turn, "text", "next step", phase=PHASE_COMMENTARY) is True


def test_the_first_words_about_a_new_task_are_progress() -> None:
    turn = TurnText()
    _read(turn, "tool_use")
    _read(turn, "text", "done")
    _read(turn, "text", "do more", role="user")
    assert _read(turn, "text", "looking", phase=PHASE_COMMENTARY) is True


def test_a_prompt_after_an_interruption_opens_a_new_task() -> None:
    turn = TurnText()
    _read(turn, "tool_use")
    _read(turn, "text", "[Request interrupted by user]", role="user")
    _read(turn, "text", "do this instead", role="user")
    assert _read(turn, "text", "looking", phase=PHASE_COMMENTARY) is True


def test_the_comment_is_kept_until_the_next_tool_call() -> None:
    turn = TurnText()
    _read(turn, "text", "two ways to do it", phase=PHASE_COMMENTARY)
    assert turn.comment == "two ways to do it"
    _read(turn, "tool_use")
    assert turn.comment == ""


def test_each_window_has_its_own_turn_until_it_goes_away() -> None:
    live_turn(1, "@1").working = True
    assert live_turn(1, "@2").working is False
    assert live_turn(1, "@1").working is True
    turn_text.forget_window("@1")
    assert live_turn(1, "@1").working is False
    turn_text._live.clear()


def test_conversation_keeps_prompts_and_answers() -> None:
    def entry(role: str, kind: str, text: str, phase: str | None = None) -> dict:
        return {"role": role, "content_type": kind, "text": text, "phase": phase}

    messages = [
        entry("user", "text", "fix it"),
        entry("assistant", "thinking", "hm"),
        entry("assistant", "text", "looking", PHASE_COMMENTARY),
        entry("assistant", "tool_use", "bash"),
        entry("assistant", "tool_result", "3000 lines"),
        entry("assistant", "local_command", "/compact"),
        entry("assistant", "text", "fixed"),
    ]
    assert [m["text"] for m in conversation(messages)] == ["fix it", "fixed"]


def test_a_short_reply_to_a_background_task_is_a_report() -> None:
    turn = TurnText()
    assert _read(turn, "text", role="user", phase=PHASE_NOTICE) is True
    _read(turn, "text", "Let me look.", phase=PHASE_COMMENTARY)
    _read(turn, "tool_use")
    _read(turn, "tool_result")
    assert turn.report is False
    assert _read(turn, "text", "Still waiting.") is False
    assert turn.report is True
    _read(turn, "text", "Something else.")
    assert turn.report is False


def test_a_long_reply_or_a_reply_to_a_person_is_no_report() -> None:
    turn = TurnText()
    _read(turn, "text", role="user", phase=PHASE_NOTICE)
    _read(turn, "text", "a" * (MAX_COMMENT + 1))
    assert turn.report is False

    _read(turn, "text", role="user", phase=PHASE_NOTICE)
    _read(turn, "text", "how is it going?", role="user")
    _read(turn, "text", "Still waiting.")
    assert turn.report is False
