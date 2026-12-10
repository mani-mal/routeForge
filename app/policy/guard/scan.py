"""Content guard scan scope and chunking (spec 5.3). Pure functions.

Two entry points, deliberately separate:
* the deterministic layer uses `deterministic_text(all_messages)` and ignores
  scope entirely;
* model layers (classifier/judge) use
  `scan_text(select_scan_messages(messages, scope))`, then `chunk`.
"""

from __future__ import annotations

from typing import Literal

from app.models import Message
from app.policy.gate import message_scan_text

CHUNK_OVERLAP = 512


def select_scan_messages(
    messages: list[Message], scope: Literal["new_turn", "all"]
) -> list[Message]:
    """`new_turn`: messages after the last assistant message (all if none).

    WARNING: `new_turn` trusts client-supplied history. A client can fabricate
    an `assistant` turn after injected text to push it out of scope. `all` is
    the safe default; `new_turn` is opt-in only.
    """
    if scope == "all":
        return list(messages)
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].role == "assistant":
            return list(messages[i + 1 :])
    return list(messages)


def scan_text(messages: list[Message]) -> str:
    """Per-message text exactly as the gate scans it (content plus tool-call
    function arguments), joined with a blank line."""
    return "\n\n".join(message_scan_text(m) for m in messages)


def deterministic_text(messages: list[Message]) -> str:
    """Text for the deterministic layer: always every message the model
    receives, regardless of scan scope. Pass the full message list."""
    return scan_text(messages)


def chunk(text: str, max_chars: int, max_chunks: int) -> tuple[list[str], bool]:
    """`max_chars` slices, each starting `max_chars - overlap` after the last so
    a phrase split at a boundary is whole in one chunk. Overflow when more than
    `max_chunks` chunks are needed (the first `max_chunks` are returned)."""
    if not text:
        return [], False
    overlap = min(CHUNK_OVERLAP, max_chars // 2)
    step = max_chars - overlap
    pieces: list[str] = []
    for start in range(0, len(text), step):
        pieces.append(text[start : start + max_chars])
        if start + max_chars >= len(text):
            break
    if len(pieces) > max_chunks:
        return pieces[:max_chunks], True
    return pieces, False
