"""Wide markdown tables become lists; everything else is left alone."""

import pytest

from ccgram.entity_formatting import convert_to_entities
from ccgram.markdown_tables import flatten_wide_tables

WHY = "because the reader is on a phone and the line is long"


def test_a_table_that_fits_a_phone_stays_a_table() -> None:
    text = "| a | b |\n|---|---|\n| 1 | 2 |"
    assert flatten_wide_tables(text) == text


def test_two_columns_become_name_and_value() -> None:
    text = (
        f"Before\n| Option | Why |\n|---|:---:|\n| **x** | {WHY} |\n| `y` | — |\nAfter"
    )
    assert flatten_wide_tables(text) == (
        f"Before\n\n- **x** — {WHY}\n- **`y`**\n\nAfter"
    )


def test_short_cells_share_one_line_with_their_column_names() -> None:
    text = (
        "| Reviewer | Layout | Colour |\n|---|---|---|\n"
        "| A rather long reviewer name | 8 | 7 |"
    )
    assert flatten_wide_tables(text).strip() == (
        "- **A rather long reviewer name** — Layout: 8 · Colour: 7"
    )


def test_long_cells_get_a_block_per_row() -> None:
    text = (
        f"| Item | Now | Next |\n|---|---|---|\n| one | {WHY} | {WHY} |\n| two | ok | |"
    )
    assert flatten_wide_tables(text).strip() == (
        f"**one**\n- Now: {WHY}\n- Next: {WHY}\n\n**two**\n- Now: ok"
    )


def test_a_row_number_joins_the_name_after_it() -> None:
    text = f"| # | Task | Note |\n|---|---|---|\n| 1 | Ship it | {WHY} |"
    assert flatten_wide_tables(text).strip() == f"- **1. Ship it** — {WHY}"


def test_an_escaped_pipe_does_not_split_a_cell() -> None:
    text = f"| Command | Why |\n|---|---|\n| a \\| b | {WHY} |"
    assert flatten_wide_tables(text).strip() == f"- **a | b** — {WHY}"


@pytest.mark.parametrize(
    "text",
    [
        f"```\n| Option | Why |\n|---|---|\n| x | {WHY} |\n```",
        f"run a | b to see {WHY}\nthen c | d",
        "no pipes at all",
    ],
    ids=["fenced", "prose", "plain"],
)
def test_text_without_a_table_is_untouched(text: str) -> None:
    assert flatten_wide_tables(text) == text


def test_messages_show_no_wide_block_and_no_heading_emoji() -> None:
    plain, entities = convert_to_entities(
        f"## Result\n\n| Option | Why |\n|---|---|\n| x | {WHY} |"
    )
    assert plain.startswith("Result\n")
    assert "|" not in plain
    assert {entity.type for entity in entities} == {"bold", "underline"}
