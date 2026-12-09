"""Content guard scan scope and chunking (spec 5.3). Pure functions."""

from __future__ import annotations

from typing import Literal

from app.models import Message


def select_scan_messages(
    messages: list[Message], scope: Literal["new_turn", "all"]
) -> list[Message]:
    """`new_turn`: messages after the last assistant message (all if none)."""
    if scope == "all":
        return list(messages)
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].role == "assistant":
            return list(messages[i + 1 :])
    return list(messages)


def scan_text(messages: list[Message]) -> str:
    # Message already flattens list content to its text parts; None is "".
    return "\n\n".join(m.content or "" for m in messages)


def chunk(text: str, max_chars: int, max_chunks: int) -> tuple[list[str], bool]:
    """Consecutive `max_chars` slices; overflow when more than `max_chunks` needed."""
    if not text:
        return [], False
    pieces = [text[i : i + max_chars] for i in range(0, len(text), max_chars)]
    if len(pieces) > max_chunks:
        return pieces[:max_chunks], True
    return pieces, False
