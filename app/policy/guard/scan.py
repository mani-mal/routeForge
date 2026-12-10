"""Content guard scan scope and chunking (spec 5.3). Pure functions.

Two entry points, deliberately separate:
* the deterministic layer uses `deterministic_text(all_messages)` and ignores
  scope entirely;
* model layers (classifier/judge) use
  `scan_text(select_scan_messages(messages, scope))`, then `chunk`.
"""

from __future__ import annotations

import json
from typing import Literal

from app.models import Message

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


def guard_message_text(m: Message) -> str:
    """Everything in one message that reaches the model: content plus each tool
    call's function name and arguments. Non-string arguments (the backend gets
    them unvalidated) are serialised so they cannot hide text. Malformed
    entries are skipped, never raised on."""
    parts = [m.content or ""]
    for tc in m.tool_calls or []:
        fn = tc.get("function") if isinstance(tc, dict) else None
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if isinstance(name, str):
            parts.append(name)
        args = fn.get("arguments")
        if isinstance(args, str):
            parts.append(args)
        elif args is not None:
            parts.append(json.dumps(args, ensure_ascii=False, sort_keys=True, default=str))
    return "\n".join(parts)


def _strings(obj: object) -> list[str]:
    """Every string a JSON-ish value carries, in a deterministic order: dict
    keys sorted, each key followed by its value's strings; list items in
    order; other scalars via `str`. Text is kept verbatim (not JSON-escaped)
    so a rule matches a phrase exactly as the model would read it."""
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        out: list[str] = []
        for k in sorted(obj, key=str):
            out.append(str(k))
            out.extend(_strings(obj[k]))
        return out
    if isinstance(obj, (list, tuple)):
        return [s for v in obj for s in _strings(v)]
    if obj is None:
        return []
    return [str(obj)]


def request_definitions_message(tools: list[dict] | None,
                                response_format: object | None) -> Message | None:
    """The client-supplied definitions forwarded to the model beside the
    messages -- `tools` (each function's name, description and parameter
    schema) and a `response_format` schema -- as one pseudo-message for the
    guard to scan, or None when there are none. They reach the model, so they
    are scanned like message text: by the deterministic rules and, appended
    after the conversation, by every model layer whatever the scan scope
    (they are re-sent on every turn). Deterministic for equal input. Guard
    view only: never sent to the answering model."""
    parts: list[str] = []
    if tools:
        parts.append("tools:")
        parts.extend(_strings(tools))
    if response_format is not None:
        parts.append("response_format:")
        parts.extend(_strings(response_format))
    if not parts:
        return None
    return Message(role="user", content="\n".join(parts))


def scan_text(messages: list[Message]) -> str:
    """Per-message guard text joined with a blank line."""
    return "\n\n".join(guard_message_text(m) for m in messages)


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
