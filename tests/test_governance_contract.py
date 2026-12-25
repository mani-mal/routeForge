"""B95 contract: the `x-routeforge-governance` hint at the HTTP boundary.

Acceptance (docs/backlog/bugs.md B95): an `onprem_only` hint on a
CLOUD-ELIGIBLE app routes on-prem or is rejected -- never sent to cloud -- on
the ordinary path, the streaming path, on failover and on a semantic-cache
hit. An unparseable hint fails closed. An app that does not opt in is
unchanged when it sends no header.

Every guarantee is asserted on what reached the backend (the recording
`acompletion` fake's CALLS), never on the trace's own claims. The pool is
shaped so the baseline genuinely routes to cloud: Azure (mid) is enabled and
the only on-prem endpoint is a frontier one, so a cheap request lands on
`azure-gpt-mid` unless something narrows it."""
from __future__ import annotations

import json
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.apps.models import RoutingOutcome
from app.gateway.backends import litellm_backend
from app.main import create_app
from tests import _litellm_fake
from tests._litellm_fake import CALLS, make_response
from tests.conftest import v1_error
from tests.onboarding.harness import (
    add_model, disable_seeded_models, install_dual_fake, onboard, set_policy_direct)

HDR = "x-routeforge-governance"
HELLO = {"messages": [{"role": "user", "content": "hello there, what is a deductible?"}]}
ONPREM_HINT = "state=M, placement=onprem_only"
GOV_KEYS = {"governance_state", "governance_narrowing", "request_policy_version"}
ALL = ["placement", "max_tier", "require_verification", "no_cache"]


def _with_azure(monkeypatch):
    import app.main as main_mod
    from app.config.loader import load_settings

    def _load():
        s = load_settings()
        providers = dict(s.serving.providers)
        providers["azure"] = providers["azure"].model_copy(update={"enabled": True})
        return s.model_copy(update={
            "serving": s.serving.model_copy(update={"providers": providers})})

    monkeypatch.setattr(main_mod, "load_settings", _load)


@contextmanager
def _client(monkeypatch):
    _with_azure(monkeypatch)
    CALLS.clear()
    with TestClient(create_app(), raise_server_exceptions=False) as c:
        disable_seeded_models(c)
        add_model(c, "gov-onprem-a", tier="frontier", price_input=1.0, price_output=1.0)
        yield c


def _app(c, app_id, narrowings=ALL, **policy):
    if narrowings is not None:
        policy["governance_narrowings"] = narrowings
    return onboard(c, app_id, **policy)


def _post(app, hint=None, payload=HELLO):
    headers = dict(app.headers)
    if hint is not None:
        headers[HDR] = hint
    return app.client.post("/v1/chat/completions", headers=headers, json=payload)


def _models_called() -> list[str]:
    return [str(k.get("model")) for k in CALLS]


def _cloud_called() -> bool:
    return any(m.startswith(("azure/", "bedrock/")) for m in _models_called())


def _validate_openai(body):
    pytest.importorskip("openai.types.chat").ChatCompletion.model_validate(body)


def _outcomes(c):
    async def go():
        async with c.app.state.db.session() as session:
            return list((await session.execute(select(RoutingOutcome))).scalars())
    return c.portal.call(go)


# --- the baseline is genuinely cloud-eligible ------------------------------------

def test_baseline_routes_to_cloud(monkeypatch):
    with _client(monkeypatch) as c:
        app = _app(c, "gov-base")
        r = _post(app)
        assert r.status_code == 200, r.text
        assert r.json()["model"] == "azure-gpt-mid"
        assert _cloud_called()


# --- ordinary path ------------------------------------------------------------------

def test_onprem_hint_routes_onprem_and_cloud_is_never_called(monkeypatch):
    with _client(monkeypatch) as c:
        app = _app(c, "gov-ord")
        r = _post(app, ONPREM_HINT)
        assert r.status_code == 200, r.text
        body = r.json()
        _validate_openai(body)
        assert body["model"] == "gov-onprem-a"
        assert CALLS and not _cloud_called(), _models_called()
        policy = body["policy"]
        assert policy["onprem_only"] is True
        assert policy["placement"] == "onprem_only"
        assert "governance:placement" in policy["placement_sources"]
        assert "governance:placement" in policy["cross_axis_rules_fired"]
        assert policy["governance_state"] == "M"
        assert policy["governance_narrowing"] == ["placement=onprem_only"]
        assert policy["request_policy_version"] != policy["app_policy_version"]
        # protection unchanged by the hint
        base = _post(app).json()["policy"]
        for axis in ("model_input_mode", "client_output_mode", "telemetry_io_mode",
                     "detection_mode", "stream_mode", "content_integrity_mode"):
            assert policy[axis] == base[axis], axis


def test_onprem_hint_with_no_onprem_model_is_rejected_never_cloud(monkeypatch):
    with _client(monkeypatch) as c:
        add_model(c, "gov-onprem-a", tier="frontier", enabled=False)
        app = _app(c, "gov-none")
        r = _post(app, ONPREM_HINT)
        assert r.status_code == 422, r.text
        err = v1_error(r)
        assert err["code"] == "no_eligible_model"
        res = next(q for q in err["conflicting_core"]["requirements"]
                   if q["id"] == "residency")
        assert res["source"] == "governance_hint"
        assert not CALLS


# --- streaming -----------------------------------------------------------------------

def test_onprem_hint_on_a_stream_routes_onprem_and_is_verified(monkeypatch):
    install_dual_fake(monkeypatch)
    with _client(monkeypatch) as c:
        app = _app(c, "gov-stream", stream_mode="stream_unverified")
        r = _post(app, ONPREM_HINT, {**HELLO, "stream": True})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/event-stream")
        assert CALLS and not _cloud_called(), _models_called()
        # floored to verified_then_stream: the backend was not asked to stream
        assert all(not k.get("stream") for k in CALLS)
        assert "ROUTEFORGE_OK" in r.text


def test_baseline_stream_is_live_and_cloud(monkeypatch):
    """The same app without the hint streams live, on cloud -- so the test
    above proves the hint, not the pool."""
    install_dual_fake(monkeypatch)
    with _client(monkeypatch) as c:
        app = _app(c, "gov-stream-b", stream_mode="stream_unverified")
        r = _post(app, None, {**HELLO, "stream": True})
        assert r.status_code == 200, r.text
        assert _cloud_called() and CALLS[-1].get("stream") is True


def test_require_verification_hint_floors_a_stream(monkeypatch):
    install_dual_fake(monkeypatch)
    with _client(monkeypatch) as c:
        app = _app(c, "gov-rv", stream_mode="stream_unverified")
        r = _post(app, "state=M, require_verification", {**HELLO, "stream": True})
        assert r.status_code == 200, r.text
        assert all(not k.get("stream") for k in CALLS)
        r2 = _post(app, "state=M, require_verification")
        assert r2.json()["policy"]["verification_verdict"] == "verified"


# --- failover --------------------------------------------------------------------------

def _fail_for(monkeypatch, failing: set[str]):
    real = litellm_backend._acompletion

    async def _call(model, call):
        CALLS.append({"model": model})
        if any(f in model for f in failing):
            raise ConnectionError("connection refused")
        return await real(model, call)

    monkeypatch.setattr(litellm_backend, "_acompletion", _call)


def test_onprem_hint_failover_stays_onprem(monkeypatch):
    with _client(monkeypatch) as c:
        add_model(c, "gov-onprem-b", tier="frontier", price_input=1.0, price_output=1.0)
        _fail_for(monkeypatch, {"gov-onprem-a"})
        app = _app(c, "gov-fo")
        r = _post(app, ONPREM_HINT)
        assert r.status_code == 200, r.text
        assert r.json()["model"] == "gov-onprem-b"
        assert r.json()["policy"]["failover_attempts"] == 1
        assert not _cloud_called(), _models_called()


def test_onprem_hint_failover_exhausted_is_502_never_cloud(monkeypatch):
    with _client(monkeypatch) as c:
        add_model(c, "gov-onprem-b", tier="frontier", price_input=1.0, price_output=1.0)
        _fail_for(monkeypatch, {"gov-onprem-a", "gov-onprem-b"})
        app = _app(c, "gov-fo-x")
        r = _post(app, ONPREM_HINT)
        assert r.status_code == 502, r.text
        assert _models_called() and not _cloud_called(), _models_called()


# --- semantic cache ---------------------------------------------------------------------

def _cache_record(body):
    return next((t for t in body.get("trace", []) if t.get("step") == "cache"), None)


def test_cloud_cache_entry_is_never_served_to_an_onprem_hinted_call(monkeypatch):
    monkeypatch.setenv("SP_SEMANTIC_CACHE", "on")
    with _client(monkeypatch) as c:
        app = _app(c, "gov-cache")
        first = _post(app)
        assert first.json()["model"] == "azure-gpt-mid"      # cloud answer cached
        assert not _cache_record(first.json())["hit"]
        sanity = _post(app)
        assert _cache_record(sanity.json())["hit"] is True    # it IS cached
        CALLS.clear()
        hinted = _post(app, ONPREM_HINT)
        assert hinted.status_code == 200, hinted.text
        assert _cache_record(hinted.json())["hit"] is False
        assert hinted.json()["model"] == "gov-onprem-a"
        assert CALLS and not _cloud_called()


def test_max_tier_hint_never_gets_a_cached_answer_from_above_the_cap(monkeypatch):
    monkeypatch.setenv("SP_SEMANTIC_CACHE", "on")
    with _client(monkeypatch) as c:
        app = _app(c, "gov-cache-t")
        first = _post(app)
        assert first.json()["model"] == "azure-gpt-mid"     # a MID answer is cached
        add_model(c, "gov-onprem-cheap", tier="cheap")
        sanity = _post(app)
        assert _cache_record(sanity.json())["hit"] is True   # still servable unhinted
        hinted = _post(app, "state=M, max_tier=cheap")
        assert hinted.status_code == 200, hinted.text
        rec = _cache_record(hinted.json())
        assert rec["hit"] is False
        assert rec["bypass_reason"] == "entry_not_in_eligible_set"
        assert hinted.json()["model"] == "gov-onprem-cheap"


def test_no_cache_bypasses_lookup_and_store(monkeypatch):
    monkeypatch.setenv("SP_SEMANTIC_CACHE", "on")
    with _client(monkeypatch) as c:
        app = _app(c, "gov-nocache")
        a = _post(app, "state=M, placement=onprem_only, no_cache")
        assert _cache_record(a.json())["bypass_reason"] == "governance_no_cache"
        # A did not STORE: the same hinted call without no_cache is a miss.
        b = _post(app, ONPREM_HINT)
        assert _cache_record(b.json())["hit"] is False
        # ...and B did store: a third identical call hits (on-prem produced).
        c3 = _post(app, ONPREM_HINT)
        assert _cache_record(c3.json())["hit"] is True
        assert c3.json()["model"] == "gov-onprem-a"
        # no_cache also refuses the lookup that would now hit
        d = _post(app, "state=M, placement=onprem_only, no_cache")
        assert _cache_record(d.json())["hit"] is False


# --- max_tier ------------------------------------------------------------------------------

def test_max_tier_with_no_candidate_names_the_hint(monkeypatch):
    with _client(monkeypatch) as c:
        app = _app(c, "gov-tier")
        r = _post(app, "state=M, max_tier=cheap")
        assert r.status_code == 422, r.text
        err = v1_error(r)
        assert err["code"] == "no_eligible_model"
        ids = [q["id"] for q in err["conflicting_core"]["requirements"]]
        assert "governance_max_tier" in ids
        assert not CALLS


# --- fail closed ---------------------------------------------------------------------------

@pytest.mark.parametrize("hint", ["", "placement=onprem_only", "state=M, hold",
                                  "state=M, placement=any", "state=M, max_tier=strong",
                                  "state=M, no_cache=1"])
def test_unparseable_hint_is_422_and_nothing_runs(monkeypatch, hint):
    with _client(monkeypatch) as c:
        app = _app(c, "gov-bad")
        r = _post(app, hint)
        assert r.status_code == 422, r.text
        err = v1_error(r)
        assert err["code"] == "invalid_governance_hint"
        assert err["type"] == "invalid_request_error" and err["param"] is None
        assert not CALLS


def test_app_without_opt_in_is_refused_when_it_sends_a_hint(monkeypatch):
    with _client(monkeypatch) as c:
        app = _app(c, "gov-noopt", narrowings=None)
        r = _post(app, ONPREM_HINT)
        assert r.status_code == 422, r.text
        assert v1_error(r)["code"] == "governance_hint_not_permitted"
        assert not CALLS


def test_narrowing_outside_the_opt_in_is_refused(monkeypatch):
    with _client(monkeypatch) as c:
        app = _app(c, "gov-sub", narrowings=["no_cache"])
        r = _post(app, ONPREM_HINT)
        assert r.status_code == 422
        err = v1_error(r)
        assert err["code"] == "governance_hint_not_permitted"
        assert "placement" in err["message"]
        ok = _post(app, "state=M, no_cache")
        assert ok.status_code == 200, ok.text


def test_app_without_opt_in_and_no_header_is_unchanged(monkeypatch):
    with _client(monkeypatch) as c:
        app = _app(c, "gov-plain", narrowings=None)
        r = _post(app)
        assert r.status_code == 200, r.text
        body = r.json()
        assert not GOV_KEYS & body["policy"].keys()
        assert not any("governance" in str(s) for s in body["policy"]["placement_sources"])
        assert body["model"] == "azure-gpt-mid"
        row = next(o for o in _outcomes(c) if o.application_id == "gov-plain")
        assert row.governance_state is None and row.governance_narrowing is None


# --- audit ------------------------------------------------------------------------------------

def test_outcome_rows_record_the_hint_ok_and_rejected(monkeypatch):
    with _client(monkeypatch) as c:
        app = _app(c, "gov-audit")
        ok = _post(app, ONPREM_HINT)
        bad = _post(app, "state=R2, max_tier=cheap")
        assert ok.status_code == 200 and bad.status_code == 422
        rows = {o.request_id: o for o in _outcomes(c) if o.application_id == "gov-audit"}
        served = rows[ok.json()["id"]]
        assert served.governance_state == "M"
        assert served.governance_narrowing == ["placement=onprem_only"]
        rejected = [o for o in rows.values() if o.status == "no_eligible"]
        assert len(rejected) == 1
        assert rejected[0].governance_state == "R2"
        assert rejected[0].governance_narrowing == ["max_tier=cheap"]


def test_state_only_hint_records_without_narrowing(monkeypatch):
    with _client(monkeypatch) as c:
        app = _app(c, "gov-state", narrowings=[])
        r = _post(app, "state=S")
        assert r.status_code == 200, r.text
        policy = r.json()["policy"]
        assert policy["governance_state"] == "S"
        assert policy["governance_narrowing"] == []
        assert r.json()["model"] == "azure-gpt-mid"     # nothing narrowed
        assert _post(app, "state=S, no_cache").status_code == 422


def test_a_custom_recognizer_match_in_the_label_is_redacted_in_all_four_places(monkeypatch):
    """M1 / security review: the label is redacted with the request's OWN
    effective detector -- the app's custom recognizers included -- once, in
    the gate, and that single value is what the response block, the outcome
    row, the trace and `request_policy_version` all carry. A REAL recognizer
    configured on the app through the admin API; nothing is monkeypatched."""
    from app.obs import export
    from app.policy.governance import GovernanceHint

    with _client(monkeypatch) as c:
        app = _app(c, "gov-redact")
        put = c.put("/admin/applications/gov-redact/privacy", json={
            "recognizers": [{"name": "CUSTNO", "regex": r"CX\d{3}", "score": 0.9}],
            "rules": []})
        assert put.status_code == 200, put.text
        r = _post(app, "state=ward.CX123, placement=onprem_only")
        assert r.status_code == 200, r.text
        policy = r.json()["policy"]
        row = next(o for o in _outcomes(c) if o.request_id == r.json()["id"])

    class _Span:
        def __init__(self):
            self.attrs = {}

        def set_attribute(self, k, v):
            self.attrs[k] = v

    root = _Span()
    export._set_governance(root, policy)
    recorded = policy["governance_state"]
    assert recorded == "ward.<CUSTNO_1>"                      # 1. response block
    assert row.governance_state == recorded                   # 2. outcome row
    assert root.attrs["sp.governance_state"] == recorded      # 3. trace
    hint = GovernanceHint(state="ward.CX123", onprem_only=True, recorded=recorded)
    assert policy["request_policy_version"] == hint.version(  # 4. version()
        policy["app_policy_version"])
    assert policy["request_policy_version"] != GovernanceHint(
        state="ward.CX123", onprem_only=True).version(policy["app_policy_version"])
    assert "CX123" not in r.text


def test_a_type_exempted_at_intake_is_still_redacted_in_the_label(monkeypatch):
    """The label is redacted at least as strictly as telemetry: the app's
    recognizers are passed to `redacted_copy` the way the exporter passes
    them, so a custom type the app exempts at intake (denylist) still comes
    out as a placeholder in the recorded label."""
    with _client(monkeypatch) as c:
        app = _app(c, "gov-exempt", pii_entity_denylist=["CUSTNO"])
        put = c.put("/admin/applications/gov-exempt/privacy", json={
            "recognizers": [{"name": "CUSTNO", "regex": r"CX\d{3}", "score": 0.9}],
            "rules": []})
        assert put.status_code == 200, put.text
        r = _post(app, "state=ward.CX123")
        assert r.status_code == 200, r.text
        recorded = r.json()["policy"]["governance_state"]
        row = next(o for o in _outcomes(c) if o.request_id == r.json()["id"])
    assert "CX123" not in recorded and "<CUSTNO" in recorded
    assert row.governance_state == recorded


def test_recorded_with_applies_the_recognizers_even_if_the_detector_exempts_the_type():
    """Unit form of the above, with a detector that DOES drop the custom type
    (a filter outside the recognizer layer): the recognizers argument -- what
    the exporter passes -- still redacts it."""
    from app.policy.detectors import RegexDetector
    from app.policy.effective import EffectiveDetector, FilteredDetector
    from app.policy.governance import GovernanceHint
    from app.policy.recognizers import CustomRecognizer
    rec = CustomRecognizer("CUSTNO", r"CX\d{3}", 0.9)
    det = FilteredDetector(EffectiveDetector(RegexDetector(), [rec]), denylist=["CUSTNO"])
    assert det.analyze("ward.CX123") == []                     # exempted at intake
    hint = GovernanceHint(state="ward.CX123").recorded_with(det, [rec])
    assert "CX123" not in hint.recorded_state and "<CUSTNO" in hint.recorded_state


def test_label_is_grammar_only_client_metadata_when_no_detector_runs(monkeypatch):
    """An app in a raw/raw posture with detection off and no consumer of a
    detector scans nothing; the label is then recorded as the grammar admits
    it (letter-first, at most 4 digits) -- client metadata, not scanned."""
    with _client(monkeypatch) as c:
        app = _app(c, "gov-raw", policy_mode="passthrough", capture_io="off",
                   escalate_residency_on_detection=False)
        r = _post(app, "state=ward.CX123")
        assert r.status_code == 200, r.text
        assert r.json()["policy"]["detection_mode"] == "off"
        assert r.json()["policy"]["governance_state"] == "ward.CX123"


def test_recorded_label_is_truncated_to_the_column_width():
    from app.policy.governance import GovernanceHint, MAX_RECORDED_LEN
    from app.policy.recognizers import CustomRecognizer
    from app.policy.effective import EffectiveDetector
    from app.policy.detectors import RegexDetector
    det = EffectiveDetector(RegexDetector(), [CustomRecognizer("A_VERY_LONG_ENTITY_TYPE", r"x", 0.9)])
    hint = GovernanceHint(state="a" + "x" * 40).recorded_with(det)
    assert len(hint.recorded_state) == MAX_RECORDED_LEN == 64
    assert "<A_VERY_LONG_ENTITY_TYPE_1>" in hint.recorded_state


def test_trace_attributes():
    from app.obs import export

    class _Span:
        def __init__(self):
            self.attrs = {}

        def set_attribute(self, k, v):
            self.attrs[k] = v

    root = _Span()
    export._set_governance(root, {"governance_state": "M",
                                  "governance_narrowing": ["placement=onprem_only",
                                                           "no_cache"],
                                  "request_policy_version": "abc123def456"})
    assert root.attrs == {"sp.governance_state": "M",
                          "sp.governance_narrowing": "placement=onprem_only,no_cache",
                          "sp.request_policy_version": "abc123def456"}
    empty = _Span()
    export._set_governance(empty, {"app_policy_version": "x"})
    assert empty.attrs == {}


# --- the admin API --------------------------------------------------------------------------

def test_admin_api_validates_and_round_trips_the_opt_in(monkeypatch):
    with _client(monkeypatch) as c:
        _app(c, "gov-admin", narrowings=None)
        put = lambda body: c.put("/admin/applications/gov-admin/policy", json=body)
        assert put({"governance_narrowings": ["no_cache", "placement"]}).status_code == 200
        got = c.get("/admin/applications/gov-admin").json()
        assert got["policy"]["governance_narrowings"] == ["placement", "no_cache"]
        for bad in (["hold"], ["no_cache", "no_cache"], "placement", [1]):
            r = put({"governance_narrowings": bad})
            assert r.status_code == 422, (bad, r.text)
        assert put({"governance_narrowings": []}).status_code == 200
        assert c.get("/admin/applications/gov-admin").json()["policy"][
            "governance_narrowings"] == []
        assert put({"reset": ["governance_narrowings"]}).status_code == 200
        assert c.get("/admin/applications/gov-admin").json()["policy"][
            "governance_narrowings"] is None
