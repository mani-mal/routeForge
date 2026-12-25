"""B81 step 1: reasoning effort -- passed through verbatim, declared per model
at onboarding, enforced as a feasible-set exclusion, recorded content-free.

The HTTP-boundary wire contract (the value reaches the backend, an unknown
value is a 422) lives in tests/test_openai_compat.py; this file covers the
rest: the enum pinned to the openai SDK, the streaming backend, the per-model
declaration and its eligibility rule, and the records.
"""
from __future__ import annotations

import asyncio
import typing

import pytest

from app.gateway.backends import litellm_backend
from app.models import REASONING_EFFORTS
from tests import _litellm_fake


def test_enum_is_exactly_the_pinned_openai_sdks():
    sdk = pytest.importorskip("openai.types.shared").ReasoningEffort
    literal = next(a for a in typing.get_args(sdk) if a is not type(None))
    assert tuple(typing.get_args(literal)) == REASONING_EFFORTS


def _backend():
    from app.config.loader import load_settings
    from app.gateway.backends.litellm_backend import LiteLLMBackend
    from tests._litellm_fake import make_test_registry
    settings = load_settings()
    return LiteLLMBackend(settings, registry=make_test_registry(settings))


def test_streaming_backend_forwards_reasoning_effort_exempt_from_drop_params(monkeypatch):
    from app.config.schema import PriceCfg
    _litellm_fake.CALLS.clear()
    monkeypatch.setattr(litellm_backend, "acompletion",
                        _litellm_fake.make_streaming_acompletion(["ok"]))

    backend = _backend()

    async def drain():
        price = PriceCfg(input=0.1, output=0.2, tier="cheap", provider="onprem")
        async for _ in backend.generate_stream(
                "local-8b", [], price, "cheap", {}, params={"reasoning_effort": "low"}):
            pass

    asyncio.run(drain())
    call = _litellm_fake.CALLS[-1]
    assert call["reasoning_effort"] == "low"
    assert call["allowed_openai_params"] == ["reasoning_effort"]
