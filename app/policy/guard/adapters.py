"""Content guard classifier protocol adapters.

A later task fills in the request builders and verdict parsers; for now this
module holds only the set of protocols an onboarded guard model may declare.
"""
from __future__ import annotations

GUARD_PROTOCOLS: tuple[str, ...] = (
    "llama_guard",
    "nemoguard_content_safety",
    "nemoguard_jailbreak_detect",
    "granite_guardian",
    "sequence_classifier",
)
