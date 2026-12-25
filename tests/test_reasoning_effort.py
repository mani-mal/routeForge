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


# --- eligibility: a declared model that leaves the level out is ineligible ----

from app.config.schema import PoolCandidate  # noqa: E402
from app.models import ExecutionPolicyContext  # noqa: E402
from app.policy import feasible  # noqa: E402
from tests._litellm_fake import CALLS, make_recording_acompletion, make_response  # noqa: E402
from tests.conftest import v1_error  # noqa: E402
from tests.onboarding.harness import add_model, disable_seeded_models  # noqa: E402


def _cand(name, efforts):
    return PoolCandidate(name=name, provider="onprem", tier="cheap",
                         reasoning_efforts=efforts)


def _reject(c, effort):
    return feasible.candidate_rejection(
        c, allowed_providers={"onprem"}, onprem_only=False, in_scope=lambda _c: True,
        requested_model=None, exclude=frozenset(), registry=None, tenant_id="t",
        data_handling=feasible.DataHandling(), reasoning_effort=effort)


def test_unsupported_level_on_a_declared_model_is_excluded_with_a_named_reason():
    r = _reject(_cand("m", ("low", "medium")), "high")
    assert r is not None and r.code == feasible.REASONING_EFFORT_UNSUPPORTED
    assert r.reason.startswith(feasible.REASON_REASONING_EFFORT_PREFIX)
    assert "'high'" in r.reason and "low, medium" in r.reason


@pytest.mark.parametrize("efforts,effort", [
    (None, "high"),             # undeclared = unknown = eligible, forwarded as-is
    (("low", "high"), "high"),  # declared and listed
    (("low",), None),           # the request names no effort
])
def test_eligible_cases(efforts, effort):
    assert _reject(_cand("m", efforts), effort) is None


def test_violations_name_the_requirement():
    v = feasible.candidate_violations(
        _cand("m", ("low",)), allowed_providers={"onprem"}, onprem_only=False,
        scope=feasible.Scope(), requested_model=None, registry=None, tenant_id="t",
        data_handling=feasible.DataHandling(), reasoning_effort="max")
    assert v == {feasible.REQ_REASONING_EFFORT}


@pytest.fixture
def served(monkeypatch):
    CALLS.clear()
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(make_response(content="ok")))
    with conformance_client() as c:
        disable_seeded_models(c)
        yield c


_ASK = [{"role": "user", "content": "Order ORD-2026-0917 went to the wrong depot. "
                                     "Work out why from the scan history."}]


def _post(app, **extra):
    return app.client.post("/v1/chat/completions", headers=app.headers,
                           json={"messages": _ASK, **extra})


def test_request_routes_around_a_model_declared_without_its_level(served):
    add_model(served, "eff-cheap-low", tier="cheap", price_input=0.01, price_output=0.01,
              reasoning_efforts=["low"])
    add_model(served, "eff-cheap-any", tier="cheap", price_input=0.5, price_output=0.5)
    app = onboard(served, "b81-route")
    r = _post(app, reasoning_effort="high")
    assert r.status_code == 200, r.text
    assert r.json()["model"] == "eff-cheap-any"
    assert CALLS[-1]["reasoning_effort"] == "high"
    # the cheaper declared model still serves its own level, and no level
    assert _post(app, reasoning_effort="low").json()["model"] == "eff-cheap-low"
    assert _post(app).json()["model"] == "eff-cheap-low"


def test_nothing_supports_the_level_is_a_422_with_a_named_core(served):
    add_model(served, "eff-only", tier="cheap", reasoning_efforts=["low", "medium"])
    app = onboard(served, "b81-core")
    CALLS.clear()
    r = _post(app, reasoning_effort="high")
    assert r.status_code == 422, r.text
    err = v1_error(r)
    core = err["conflicting_core"]
    assert [q["id"] for q in core["requirements"]] == ["reasoning_effort"]
    req = core["requirements"][0]
    assert req["security"] is False and req["source"] == "request"
    assert req["detail"] == {"value": "high"}
    assert "reasoning effort" in err["message"]
    assert not CALLS


def test_a_pinned_model_without_the_level_says_why(served):
    add_model(served, "eff-pin", tier="cheap", reasoning_efforts=["low"])
    add_model(served, "eff-other", tier="cheap")
    app = onboard(served, "b81-pin")
    r = _post(app, model="eff-pin", reasoning_effort="high")
    assert r.status_code == 422, r.text
    assert "reasoning effort" in v1_error(r)["message"]
    assert "'high'" in v1_error(r)["message"]


# --- rule 8: a client's effort never lowers the hard floor --------------------

def _floor_settings():
    from app.config.loader import load_settings
    s0 = load_settings()
    prov = dict(s0.serving.providers)
    for p in ("azure", "bedrock"):
        prov[p] = prov[p].model_copy(update={"enabled": True})
    pool = [c.model_copy(update={"reasoning_efforts": ("low",)}) if c.tier == "frontier" else c
            for c in s0.routing.model_pool]
    return s0.model_copy(update={
        "serving": s0.serving.model_copy(update={"providers": prov}),
        "routing": s0.routing.model_copy(update={"model_pool": pool})})


def _floor_ctx(s, effort):
    from app.apps.policy import AppPolicyView
    from app.policy.context import build_context
    ctx = build_context(s, "r", "t", [], None, app_policy=AppPolicyView(residency="any"))
    return ctx.model_copy(update={"risk_class": "high", "reasoning_effort": effort})


def test_effort_that_only_sub_floor_models_support_is_rejected_not_served_below_the_floor():
    """High risk floors at frontier. The only frontier model declares `low`
    only; a request for `high` must not be served by the mid model below the
    floor (rule 8: only policy lowers it) -- it rejects, naming both."""
    from app.errors import NoEligibleCandidate
    from app.routing.router import Router
    s = _floor_settings()
    assert s.routing.risk_floors["high"] == "frontier"
    with pytest.raises(NoEligibleCandidate) as e:
        Router(s, registry=None).select(_floor_ctx(s, "high"), 20, 0.1, None)
    core = e.value.core
    assert core is not None and set(core.ids()) == {"reasoning_effort", "risk_floor"}
    assert "reasoning effort" in str(e.value)


def test_effort_the_floor_model_supports_still_serves_at_the_floor():
    from app.routing.router import Router
    s = _floor_settings()
    d = Router(s, registry=None).select(_floor_ctx(s, "low"), 20, 0.1, None)
    assert d.chosen.tier == "frontier"


# --- recorded: DecisionRecord, trace, routing_outcomes ------------------------

from sqlalchemy import select  # noqa: E402

from app.apps.models import RoutingOutcome  # noqa: E402


def _outcomes(c):
    async def go():
        async with c.app.state.db.session() as session:
            return list((await session.execute(select(RoutingOutcome))).scalars())
    return c.portal.call(go)


def test_effort_is_recorded_on_the_router_record_and_the_outcome_row(served):
    add_model(served, "eff-rec", tier="cheap", reasoning_efforts=["low"])
    app = onboard(served, "b81-rec")
    ok = _post(app, reasoning_effort="low")
    plain = _post(app)
    bad = _post(app, reasoning_effort="high")
    assert ok.status_code == 200 and plain.status_code == 200 and bad.status_code == 422
    router = [r for r in ok.json()["trace"] if r["step"] == "router"]
    assert router and all(r["reasoning_effort"] == "low" for r in router)
    # absent from the record when the client sent none (records as before)
    assert all("reasoning_effort" not in r for r in plain.json()["trace"])
    rows = {o.request_id: o for o in _outcomes(served) if o.application_id == "b81-rec"}
    assert rows[ok.json()["id"]].reasoning_effort == "low"
    assert rows[plain.json()["id"]].reasoning_effort is None
    rejected = [o for o in rows.values() if o.status == "no_eligible"]
    assert len(rejected) == 1 and rejected[0].reasoning_effort == "high"
    assert rejected[0].conflicting_core["requirements"][0]["id"] == "reasoning_effort"


def test_export_includes_the_column(served):
    add_model(served, "eff-exp", tier="cheap")
    app = onboard(served, "b81-exp")
    assert _post(app, reasoning_effort="medium").status_code == 200
    import json as _json
    r = served.get("/admin/outcomes/export", params={"application_id": "b81-exp"})
    assert r.status_code == 200, r.text
    rows = [_json.loads(line)["outcome"] for line in r.text.splitlines() if line.strip()]
    mine = [x for x in rows if x.get("application_id") == "b81-exp"]
    assert mine and mine[0]["reasoning_effort"] == "medium"


def test_trace_router_span_carries_the_effort_or_unset(monkeypatch):
    from app.obs import export as export_mod
    from app.obs import otel
    from tests.test_decision_certificate import _cert_sample
    from tests.test_decision_certificate import mem_provider as _mp  # noqa: F401
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    def spans_for(rec_extra):
        mem = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(otel.RedactingSpanExporter(mem)))
        monkeypatch.setattr(otel, "_provider", provider)
        kw = _cert_sample()
        kw["trace"][0].update({"step": "router", **rec_extra})
        export_mod.export_trace(**kw)
        provider.force_flush()
        return {s.name: s.attributes for s in mem.get_finished_spans()}

    assert spans_for({"reasoning_effort": "xhigh"})["serving.router"]["sp.reasoning_effort"] == "xhigh"
    assert spans_for({})["serving.router"]["sp.reasoning_effort"] == "unset"


# --- security: another app's scoped endpoint is never disclosed ---------------

def test_pinning_another_apps_model_reads_exactly_like_an_unknown_slug(served):
    """A model scoped to another application, whose declaration leaves out
    the requested level, must answer exactly as a slug that does not exist --
    no 'reasoning effort' reason naming its declared levels."""
    add_model(served, "eff-secret", tier="cheap", allowed_app_ids=["someone-else"],
              reasoning_efforts=["xhigh"])
    add_model(served, "eff-public", tier="cheap")
    app = onboard(served, "b81-sec-pin")
    scoped = _post(app, model="eff-secret", reasoning_effort="high")
    unknown = _post(app, model="eff-nosuch", reasoning_effort="high")
    assert scoped.status_code == unknown.status_code == 422
    s_err, u_err = v1_error(scoped), v1_error(unknown)
    assert s_err["code"] == u_err["code"]
    assert s_err["message"].replace("eff-secret", "X") == u_err["message"].replace("eff-nosuch", "X")
    assert "xhigh" not in scoped.text and "reasoning effort" not in scoped.text


def test_conflicting_core_and_explanation_never_show_another_apps_endpoint(served):
    add_model(served, "eff-secret", tier="cheap", allowed_app_ids=["someone-else"],
              reasoning_efforts=["xhigh"])
    add_model(served, "eff-mine", tier="cheap", reasoning_efforts=["low"])
    app = onboard(served, "b81-sec-core")
    r = _post(app, reasoning_effort="high")
    assert r.status_code == 422, r.text
    err = v1_error(r)
    assert "eff-secret" not in r.text and "xhigh" not in r.text
    # exactly one effort exclusion is explained: this app's own model
    assert err["message"].count("excluded · reasoning effort") == 1
    assert "reasoning_effort" in [q["id"] for q in err["conflicting_core"]["requirements"]]


# --- cloud providers get litellm's own mapping; only on-prem is exempted ------
#
# What litellm itself makes of each call's kwargs, at `get_optional_params`
# level: the on-prem OpenAI-compatible path keeps the raw value; Bedrock never
# gets the raw field forced through (litellm maps effort to `thinking` itself);
# Azure gets exactly what it got before B81 (drop_params, native mapping).

def _cloud_backend():
    from app.config.loader import load_settings
    from app.gateway.backends.litellm_backend import LiteLLMBackend
    from tests._litellm_fake import make_test_registry
    s = load_settings()
    prov = dict(s.serving.providers)
    for p in ("azure", "bedrock"):
        prov[p] = prov[p].model_copy(update={"enabled": True})
    s = s.model_copy(update={"serving": s.serving.model_copy(update={"providers": prov})})
    return LiteLLMBackend(s, registry=make_test_registry(s))


def _sent(monkeypatch, model, params):
    from app.config.schema import PriceCfg
    _litellm_fake.CALLS.clear()
    monkeypatch.setattr(litellm_backend, "acompletion",
                        _litellm_fake.make_recording_acompletion(_litellm_fake.make_response()))
    backend = _cloud_backend()
    price = PriceCfg(input=0.1, output=0.2, tier="cheap", provider="onprem")
    asyncio.run(backend.generate(model, [], price, "cheap", {}, params=params))
    return _litellm_fake.CALLS[-1]


def _optional(call):
    from litellm import get_llm_provider
    from litellm.utils import get_optional_params
    model, provider, _, _ = get_llm_provider(call["model"])
    keys = ("reasoning_effort", "drop_params", "allowed_openai_params")
    return get_optional_params(model=model, custom_llm_provider=provider,
                               messages=[{"role": "user", "content": "hi"}],
                               **{k: call[k] for k in keys if k in call})


def test_onprem_openai_path_keeps_the_raw_value(monkeypatch):
    call = _sent(monkeypatch, "local-8b", {"reasoning_effort": "high"})
    assert call["model"].startswith("openai/")
    assert _optional(call)["reasoning_effort"] == "high"


def test_bedrock_never_gets_the_raw_field_forced_through(monkeypatch):
    call = _sent(monkeypatch, "bedrock-frontier", {"reasoning_effort": "high"})
    assert "allowed_openai_params" not in call
    assert call["drop_params"] is True
    assert "reasoning_effort" not in _optional(call)


def test_azure_gets_exactly_what_it_got_before(monkeypatch):
    with_effort = _sent(monkeypatch, "azure-gpt-mid", {"reasoning_effort": "high"})
    before = _sent(monkeypatch, "azure-gpt-mid", {})
    assert "allowed_openai_params" not in with_effort
    assert with_effort["drop_params"] is True
    assert _optional(with_effort) == _optional(before)


def _core_for(x_efforts):
    """App A asks for `high`. X is scoped to another app (and may declare a
    list without `high`); Y is A's own model but outside A's allowed_tiers.
    Nothing is eligible either way -- the core must not move with X's
    declaration, which A may not see."""
    import contextlib
    with contextlib.ExitStack() as stack:
        c = stack.enter_context(conformance_client())
        disable_seeded_models(c)
        add_model(c, "eff-x", tier="cheap", allowed_app_ids=["someone-else"],
                  reasoning_efforts=x_efforts)
        add_model(c, "eff-y", tier="mid")
        app = onboard(c, "b81-xy", allowed_tiers=["cheap"])
        r = _post(app, reasoning_effort="high")
        assert r.status_code == 422, r.text
        return v1_error(r)["conflicting_core"]


def test_core_never_depends_on_another_apps_declaration(monkeypatch):
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(make_response(content="ok")))
    declared, undeclared = _core_for(["low"]), _core_for(None)
    assert declared == undeclared
    assert "reasoning_effort" not in [q["id"] for q in declared["requirements"]]


def test_violations_skip_effort_when_the_app_allowlist_is_violated():
    class _Reg:
        def is_allowed_for_app(self, slug, tenant_id):
            return False
    v = feasible.candidate_violations(
        _cand("x", ("low",)), allowed_providers={"onprem"}, onprem_only=False,
        scope=feasible.Scope(), requested_model=None, registry=_Reg(), tenant_id="t",
        data_handling=feasible.DataHandling(), reasoning_effort="high")
    assert feasible.REQ_ENDPOINT_APP_ALLOWLIST in v
    assert feasible.REQ_REASONING_EFFORT not in v


# --- config lint and snapshot validation catch a typo'd level ----------------

def test_lint_flags_an_unknown_level_on_a_yaml_pool_entry():
    import copy
    from app.config.lint import lint_settings
    from app.config.loader import load_settings
    s = copy.deepcopy(load_settings())
    s.routing.model_pool[0].reasoning_efforts = ("low", "High")
    errs = [e for e in lint_settings(s) if "REASONING_EFFORT_UNKNOWN" in e]
    assert errs and "High" in errs[0] and s.routing.model_pool[0].name in errs[0]
    s.routing.model_pool[0].reasoning_efforts = ()
    assert any("REASONING_EFFORT_UNKNOWN" in e for e in lint_settings(s))
    s.routing.model_pool[0].reasoning_efforts = ("low", "high")
    assert not any("REASONING_EFFORT_UNKNOWN" in e for e in lint_settings(s))


@pytest.mark.parametrize("bad", [["High"], [], "high", [3]])
def test_snapshot_row_with_a_bad_declaration_fails_clearly(bad):
    from app.eval.scenario import SnapshotError, validate_snapshot
    from tests.eval.sim_fixtures import make_snapshot, onboarded_row
    snap = make_snapshot(onboarded=[onboarded_row("local-cheap", "cheap", reasoning_efforts=bad)])
    with pytest.raises(SnapshotError) as e:
        validate_snapshot(snap)
    assert "reasoning_efforts" in str(e.value)


def test_snapshot_row_with_a_good_or_absent_declaration_validates():
    from app.eval.scenario import validate_snapshot
    from tests.eval.sim_fixtures import make_snapshot, onboarded_row
    validate_snapshot(make_snapshot(onboarded=[
        onboarded_row("a", "cheap", reasoning_efforts=["low", "high"]),
        onboarded_row("b", "cheap", reasoning_efforts=None),
        onboarded_row("c", "cheap")]))


# --- HTTP boundary: the streaming path and a failover hop carry the effort ---

def test_streamed_request_carries_the_effort_to_the_backend(monkeypatch):
    from tests.onboarding.harness import install_dual_fake
    CALLS.clear()
    install_dual_fake(monkeypatch)
    with conformance_client() as c:
        app = onboard(c, "b81-stream", stream_mode="stream_unverified")
        r = app.client.post("/v1/chat/completions", headers=app.headers, json={
            "messages": _ASK, "stream": True, "reasoning_effort": "medium"})
        assert r.status_code == 200, r.text
        assert "[DONE]" in r.text
    assert CALLS[-1]["stream"] is True
    assert CALLS[-1]["reasoning_effort"] == "medium"
    assert CALLS[-1]["allowed_openai_params"] == ["reasoning_effort"]


def test_failover_hop_carries_the_effort(served, monkeypatch):
    add_model(served, "eff-fail-a", tier="cheap", price_input=0.01, price_output=0.01)
    add_model(served, "eff-fail-b", tier="cheap", price_input=0.02, price_output=0.02)
    app = onboard(served, "b81-failover")
    CALLS.clear()

    async def first_fails(**kwargs):
        CALLS.append(kwargs)
        if len(CALLS) == 1:
            raise RuntimeError("upstream connection reset")
        return make_response(content="ok")

    monkeypatch.setattr(litellm_backend, "acompletion", first_fails)
    r = _post(app, reasoning_effort="xhigh")
    assert r.status_code == 200, r.text
    assert len(CALLS) == 2 and CALLS[0]["model"] != CALLS[1]["model"]
    assert all(k["reasoning_effort"] == "xhigh" for k in CALLS)
    hops = [h for h in r.json()["trace"] if h["step"] in ("router", "gateway")]
    assert len(hops) == 2 and all(h["reasoning_effort"] == "xhigh" for h in hops)
