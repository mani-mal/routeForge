"""B81 step 2a Task 2: the per-app reasoning-effort fields -- stored on
`AppPolicy`, carried on `AppPolicyView`, validated by the admin API, folded
into `app_policy_version`, exported in the config snapshot, and resolved onto
the policy context by `build_context`.

A stored value that cannot be parsed denies the app to `off` (rule 5); the
admin API refuses the same value on write with a 422 naming the field.
"""
from __future__ import annotations

import dataclasses

import pytest

from app.apps.policy import AppPolicyView
from app.config.loader import load_settings
from app.config.schema import EffortLevelsCfg, ReasoningEffortRoutingCfg
from app.policy.context import build_context
from app.routing.effort import effort_app_field_errors, resolve_effort_policy
from tests._litellm_fake import make_test_registry
from tests.onboarding.harness import conformance_client, onboard

_S = load_settings()
APP = "b81-effort"
FIELDS = ("reasoning_effort_routing", "reasoning_effort_sample_rate",
          "reasoning_effort_workloads")


def _settings(mode: str = "enforce", **cfg):
    block = ReasoningEffortRoutingCfg(mode=mode, **cfg)
    return _S.model_copy(update={
        "routing": _S.routing.model_copy(update={"reasoning_effort_routing": block})})


@pytest.fixture
def admin():
    with conformance_client() as c:
        onboard(c, APP)
        yield c


def _put(c, body):
    return c.put(f"/admin/applications/{APP}/policy", json=body)


# --- the view carries the names resolve_effort_policy reads -------------------

def test_view_has_the_three_fields_resolve_reads():
    names = {f.name for f in dataclasses.fields(AppPolicyView)}
    assert set(FIELDS) <= names
    view = AppPolicyView()
    assert all(getattr(view, f) is None for f in FIELDS)


# --- admin API ----------------------------------------------------------------

def test_put_and_get_round_trip(admin):
    body = {"reasoning_effort_routing": "enforce", "reasoning_effort_sample_rate": 0.8,
            "reasoning_effort_workloads": {"claims": "low"}}
    r = _put(admin, body)
    assert r.status_code == 200, r.text
    got = admin.get(f"/admin/applications/{APP}").json()
    for k, v in body.items():
        assert got["policy"][k] == v
    # The shipped deployment has no block: ceiling off, so the effective mode
    # is off whatever the app stored.
    assert got["effective"]["reasoning_effort_routing"] == "off"
    assert got["effective"]["reasoning_effort_sample_rate"] == 0.8

    r = _put(admin, {"reset": list(FIELDS)})
    assert r.status_code == 200, r.text
    assert all(r.json()["policy"][k] is None for k in FIELDS)


@pytest.mark.parametrize("field, value", [
    ("reasoning_effort_routing", "on"),
    ("reasoning_effort_routing", "ENFORCE"),
    ("reasoning_effort_sample_rate", 1.5),
    ("reasoning_effort_sample_rate", -0.1),
    ("reasoning_effort_sample_rate", True),
    ("reasoning_effort_sample_rate", "0.5"),
    ("reasoning_effort_workloads", ["low"]),
    ("reasoning_effort_workloads", {}),
    ("reasoning_effort_workloads", {"Bad!": "low"}),
    ("reasoning_effort_workloads", {"claims": "xhigh"}),   # outside low..high
    ("reasoning_effort_workloads", {"claims": "huge"}),
    ("reasoning_effort_workloads", {"claims": 3}),
])
def test_422s(admin, field, value):
    # Review Focus 5.
    r = _put(admin, {field: value})
    assert r.status_code == 422, r.text
    assert field in r.text
    # A refused write stores nothing.
    stored = admin.get(f"/admin/applications/{APP}").json()["policy"] or {}
    assert stored.get(field) is None


def test_field_errors_function_is_the_one_validator():
    levels = ("low", "high")
    assert effort_app_field_errors(None, None, None, levels=levels) == []
    assert effort_app_field_errors("shadow", 0.0, {"claims": "high"}, levels=levels) == []
    errs = effort_app_field_errors("on", True, {"claims": "max"}, levels=levels)
    assert len(errs) == 3
    assert [e.split()[0] for e in errs] == list(FIELDS)


# --- app_policy_version -------------------------------------------------------

def test_version_folds_only_when_set():
    base = AppPolicyView(residency="any")
    v0 = base.version()
    assert AppPolicyView(residency="any", reasoning_effort_routing=None,
                         reasoning_effort_sample_rate=None,
                         reasoning_effort_workloads=None).version() == v0
    # By value: computed on 6da33f0 (before the three fields existed), so a
    # fold that leaks into apps that set none of them is caught.
    assert v0 == "39260c5ee1ad"
    assert AppPolicyView(residency="onprem_only", policy_mode="passthrough",
                         adaptive_routing="shadow").version() == "d71a0be55f4e"
    seen = {v0}
    for f, v in (("reasoning_effort_routing", "enforce"),
                 ("reasoning_effort_sample_rate", 0.8),
                 ("reasoning_effort_workloads", (("claims", "low"),))):
        vf = dataclasses.replace(base, **{f: v}).version()
        assert vf not in seen
        seen.add(vf)


def test_version_never_raises_on_an_unparseable_stored_map():
    from app.apps.policy import effort_pairs
    view = AppPolicyView(reasoning_effort_workloads=effort_pairs(["low"]))
    assert view.version()
    hash(view)


# --- deny to off --------------------------------------------------------------

def test_stored_out_of_range_denies_to_off():
    # Review Focus 1: stored under low..high, then the operator narrows the range.
    view = AppPolicyView(reasoning_effort_routing="enforce",
                         reasoning_effort_workloads=(("claims", "high"),))
    wide = resolve_effort_policy(_settings(), view, "claims")
    assert (wide.mode, wide.level) == ("enforce", "high")
    narrow = _settings(levels=EffortLevelsCfg(min="low", max="medium"))
    pol = resolve_effort_policy(narrow, view, "claims")
    assert pol.mode == "off" and pol.level is None


@pytest.mark.parametrize("field, value", [
    ("reasoning_effort_sample_rate", True),
    ("reasoning_effort_sample_rate", "x"),
    ("reasoning_effort_sample_rate", 2.0),
    ("reasoning_effort_workloads", (("claims", "huge"),)),
    ("reasoning_effort_workloads", ("<unparseable>",)),
    ("reasoning_effort_routing", "ENFORCE"),
])
def test_hand_edited_bad_value_denies_to_off(field, value):
    kw = {"reasoning_effort_routing": "enforce", field: value}
    view = AppPolicyView(**kw)
    pol = resolve_effort_policy(_settings(default="low"), view, "claims")
    assert pol.mode == "off"


def test_policy_view_from_survives_a_non_map_row():
    """A hand-edited JSON column holding a list must not make the view raise
    or become unhashable; the app then resolves to off."""
    from types import SimpleNamespace

    from app.apps.policy import policy_view_from
    row = SimpleNamespace(**{c: None for c in _policy_columns()})
    row.reasoning_effort_routing = "enforce"
    row.reasoning_effort_workloads = ["low", {"x": 1}]
    view = policy_view_from(SimpleNamespace(policy=row, default_residency="any"))
    hash(view)
    assert resolve_effort_policy(_settings(default="low"), view, None).mode == "off"


def _policy_columns():
    from app.apps.models import AppPolicy
    return [c.key for c in AppPolicy.__table__.columns]


# --- carried from the Task 1 review: deployment-side denies -------------------

@pytest.mark.parametrize("lo, hi", [("high", "low"), ("low", "huge"), ("tiny", "high")])
def test_inverted_or_unknown_deployment_levels_resolve_to_off(lo, hi):
    s = _settings(levels=EffortLevelsCfg(min=lo, max=hi), default="low")
    view = AppPolicyView(reasoning_effort_routing="enforce")
    pol = resolve_effort_policy(s, view, None)
    assert pol.mode == "off" and pol.level is None


def test_deployment_level_outside_levels_resolves_to_off():
    view = AppPolicyView(reasoning_effort_routing="enforce")
    s = _settings(default="xhigh")                       # max is high
    assert resolve_effort_policy(s, view, None).mode == "off"
    s = _settings(workloads={"claims": "xhigh"})
    assert resolve_effort_policy(s, view, "claims").mode == "off"


# --- the context ----------------------------------------------------------------

def test_build_context_carries_effort_policy():
    s = _settings()
    view = AppPolicyView(residency="any", reasoning_effort_routing="enforce",
                         reasoning_effort_workloads=(("claims", "low"),))
    ctx = build_context(s, "req-e", "acme", [], None, app_policy=view,
                        registry=make_test_registry(s), workload="claims")
    assert ctx.effort_policy.mode == "enforce"
    assert ctx.effort_policy.level == "low"
    assert ctx.effort_policy.level_source == "workload_table"


def test_build_context_effort_never_moves_placement():
    """Rule 2a: the effort fields change nothing placement or eligibility reads."""
    s = _settings()
    reg = make_test_registry(s)
    plain = build_context(s, "req-e", "acme", [], None,
                          app_policy=AppPolicyView(residency="any"), registry=reg,
                          workload="claims")
    opted = build_context(s, "req-e", "acme", [], None, registry=reg, workload="claims",
                          app_policy=AppPolicyView(
                              residency="any", reasoning_effort_routing="enforce",
                              reasoning_effort_workloads=(("claims", "low"),)))
    for f in ("onprem_only", "allowed_providers", "allowed_models", "sensitivity",
              "risk_class", "require_verification"):
        assert getattr(plain, f) == getattr(opted, f), f


# --- the snapshot ----------------------------------------------------------------

def test_snapshot_round_trip(admin):
    from app.apps.policy import load_policy_view
    from app.eval import scenario
    body = {"reasoning_effort_routing": "shadow", "reasoning_effort_sample_rate": 0.5,
            "reasoning_effort_workloads": {"claims": "low", "extraction": "medium"}}
    assert _put(admin, body).status_code == 200
    doc = admin.get("/admin/config-snapshot").json()
    entry = next(a for a in doc["apps"] if a["application_id"] == APP)
    assert entry["policy"]["reasoning_effort_workloads"] == body["reasoning_effort_workloads"]
    rebuilt = scenario._app_policy_view(entry["policy"], APP)

    async def _load():
        async with admin.app.state.db.session() as session:
            return await load_policy_view(session, APP)
    live = admin.portal.call(_load)
    assert rebuilt == live
    assert rebuilt.version() == live.version()
