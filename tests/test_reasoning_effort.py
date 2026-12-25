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


# --- the per-model declaration at onboarding ----------------------------------

from app.apps.probe import ProbeResult  # noqa: E402
from tests.onboarding.harness import conformance_client, onboard  # noqa: E402

BODY = {"slug": "ep-effort", "display_name": "ep-effort", "tier": "cheap",
        "endpoint": "http://test-local/v1", "price_input": 0.1, "price_output": 0.1}


@pytest.fixture
def admin(monkeypatch):
    async def healthy(*a, **kw):
        return ProbeResult(True, "ok")
    monkeypatch.setattr("app.api.admin_routes.probe_endpoint", healthy)
    with conformance_client() as c:
        onboard(c, "b81-admin")
        yield c


def _listed(c, slug="ep-effort"):
    return {m["slug"]: m for m in c.get("/admin/infra/models").json()}[slug]


def test_declaration_round_trips_canonically_and_defaults_to_null(admin):
    assert admin.post("/admin/infra/models", json=BODY).status_code == 200
    assert _listed(admin)["reasoning_efforts"] is None
    body = {**BODY, "reasoning_efforts": ["high", "low", "low", "none"]}
    assert admin.put("/admin/infra/models/ep-effort", json=body).status_code == 200
    # de-duplicated, in the SDK's canonical order
    assert _listed(admin)["reasoning_efforts"] == ["none", "low", "high"]
    # full-replace like the other optional declarations: omitted clears
    assert admin.put("/admin/infra/models/ep-effort", json=BODY).status_code == 200
    assert _listed(admin)["reasoning_efforts"] is None


@pytest.mark.parametrize("value", [[], ["extreme"], ["HIGH"], "high", [3]])
def test_declaration_must_be_a_non_empty_list_of_known_levels(admin, value):
    r = admin.post("/admin/infra/models", json={**BODY, "reasoning_efforts": value})
    assert r.status_code == 422, r.text


def test_snapshot_exports_the_declaration(admin):
    body = {**BODY, "reasoning_efforts": ["low", "medium"]}
    assert admin.post("/admin/infra/models", json=body).status_code == 200
    doc = admin.get("/admin/config-snapshot").json()
    row = next(o for o in doc["onboarded"] if o["slug"] == "ep-effort")
    assert row["reasoning_efforts"] == ["low", "medium"]


def test_registry_carries_the_declaration_onto_the_candidate(admin):
    body = {**BODY, "reasoning_efforts": ["low"]}
    assert admin.post("/admin/infra/models", json=body).status_code == 200
    reg = admin.app.state.registry
    cand = next(c for c in reg.effective_pool() if c.name == "ep-effort")
    assert cand.reasoning_efforts == ("low",)


def test_a_declaration_changes_the_registry_version(admin):
    reg = admin.app.state.registry
    assert admin.post("/admin/infra/models", json=BODY).status_code == 200
    before = reg.registry_version()
    body = {**BODY, "reasoning_efforts": ["low"]}
    assert admin.put("/admin/infra/models/ep-effort", json=body).status_code == 200
    assert reg.registry_version() != before
