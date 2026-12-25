"""B81 step 2a: `app/routing/effort.py::resolve_effort_policy` -- the
per-request reasoning-effort policy carried on the context.

Effective mode = min(deployment ceiling, app setting), ordered
off < shadow < enforce; an app with no setting is capped at `shadow` (the B108
matrix). The level is the app's workload entry, else the deployment's, else
`default`. Any unparseable stored per-app value denies the app to `off`.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.config.loader import load_settings
from app.config.schema import EffortLevelsCfg, ReasoningEffortRoutingCfg
from app.models import EffortPolicy, ExecutionPolicyContext
from app.routing.effort import (EFFORT_ARMS, EFFORT_REASONS, EFFORT_SOURCES,
                                UNCAPPED_MAX, level_rank, parse_effort_workloads,
                                resolve_effort_policy)

_S = load_settings()

#: `routing_policy_version` of the shipped config. The block ships commented
#: out, so adding it must not move this hash.
SHIPPED_ROUTING_POLICY_VERSION = "34e96a9a666b"


def _settings(mode: str = "off", **cfg):
    block = ReasoningEffortRoutingCfg(mode=mode, **cfg)
    return _S.model_copy(update={
        "routing": _S.routing.model_copy(update={"reasoning_effort_routing": block})})


def _app(mode=None, rate=None, workloads=None):
    return SimpleNamespace(reasoning_effort_routing=mode,
                           reasoning_effort_sample_rate=rate,
                           reasoning_effort_workloads=workloads)


# (ceiling, app setting, effective) -- design §4.1.
_TABLE = [
    ("off", None, "off"), ("off", "off", "off"), ("off", "shadow", "off"),
    ("off", "enforce", "off"),
    ("shadow", None, "shadow"), ("shadow", "off", "off"), ("shadow", "shadow", "shadow"),
    ("shadow", "enforce", "shadow"),
    ("enforce", None, "shadow"), ("enforce", "off", "off"),
    ("enforce", "shadow", "shadow"), ("enforce", "enforce", "enforce"),
]


@pytest.mark.parametrize("ceiling, app_mode, effective", _TABLE)
def test_ceiling_matrix(ceiling, app_mode, effective):
    pol = resolve_effort_policy(_settings(ceiling), _app(app_mode), None)
    assert pol.mode == effective
    assert pol.ceiling == ceiling


@pytest.mark.parametrize("ceiling", ["off", "shadow", "enforce"])
def test_no_app_policy_inherits_capped_at_shadow(ceiling):
    expected = {"off": "off", "shadow": "shadow", "enforce": "shadow"}[ceiling]
    assert resolve_effort_policy(_settings(ceiling), None, None).mode == expected


def test_unknown_ceiling_denies_to_off():
    assert resolve_effort_policy(_settings("on"), _app("enforce"), None).mode == "off"


@pytest.mark.parametrize("bad", ["on", 1, True])
def test_unparseable_app_mode_denies_to_off(bad):
    pol = resolve_effort_policy(_settings("enforce", default="medium"), _app(bad), None)
    assert pol.mode == "off"


@pytest.mark.parametrize("bad", [True, "0.5", -0.1, 1.5, float("nan")])
def test_unparseable_sample_rate_denies_to_off(bad):
    pol = resolve_effort_policy(_settings("enforce"), _app("enforce", rate=bad), None)
    assert pol.mode == "off"


def test_sample_rate_is_carried():
    pol = resolve_effort_policy(_settings("enforce"), _app("enforce", rate=0.8), None)
    assert pol.mode == "enforce" and pol.sample_rate == 0.8
    assert resolve_effort_policy(_settings("enforce"), _app("enforce"), None).sample_rate == 1.0


@pytest.mark.parametrize("bad", [["claims", "low"], "low", 1, {"claims": "huge"},
                                 {"Claims!": "low"}, {"claims": 1}])
def test_unparseable_app_workloads_deny_to_off(bad):
    s = _settings("enforce", workloads={"claims": "medium"})
    pol = resolve_effort_policy(s, _app("enforce", workloads=bad), "claims")
    assert pol.mode == "off"
    assert pol.level is None


def test_stored_level_outside_narrowed_range_denies_to_off():
    # Review Focus 1: the operator narrows `levels` after an app stored a level
    # that is now outside it. The app denies to off; it never raises.
    s = _settings("enforce", levels=EffortLevelsCfg(min="low", max="medium"))
    pol = resolve_effort_policy(s, _app("enforce", workloads={"claims": "high"}), "claims")
    assert pol.mode == "off" and pol.level is None


def test_app_workload_map_overrides_key_by_key():
    s = _settings("enforce", workloads={"extraction": "low", "claims": "medium"})
    app = _app("enforce", workloads={"claims": "low"})
    claims = resolve_effort_policy(s, app, "claims")
    assert (claims.level, claims.level_source) == ("low", "workload_table")
    extraction = resolve_effort_policy(s, app, "extraction")
    assert (extraction.level, extraction.level_source) == ("low", "workload_table")


@pytest.mark.parametrize("workload", [None, "unknown-slug"])
def test_missing_workload_falls_to_default(workload):
    # Review Focus 4.
    s = _settings("enforce", default="medium", workloads={"claims": "low"})
    pol = resolve_effort_policy(s, _app("enforce"), workload)
    assert (pol.level, pol.level_source) == ("medium", "default")
    s_none = _settings("enforce", default=None, workloads={"claims": "low"})
    pol = resolve_effort_policy(s_none, _app("enforce"), workload)
    assert pol.level is None and pol.level_source is None


def test_levels_max_is_carried():
    s = _settings("enforce", levels=EffortLevelsCfg(min="low", max="xhigh"))
    assert resolve_effort_policy(s, None, None).levels_max == "xhigh"


def test_absent_block_is_off():
    s = load_settings()
    assert s.routing.reasoning_effort_routing.mode == "off"
    assert s.routing_policy_version == SHIPPED_ROUTING_POLICY_VERSION
    assert resolve_effort_policy(s, None, "claims") == EffortPolicy(
        ceiling="off", mode="off", levels_max="high")


def test_context_carries_off_policy_by_default():
    field = ExecutionPolicyContext.model_fields["effort_policy"]
    assert field.default == EffortPolicy()
    assert field.default.mode == "off" and field.default.level is None


def test_parse_effort_workloads():
    levels = ("low", "high")
    assert parse_effort_workloads(None, levels) == (None, True)
    assert parse_effort_workloads({"claims": "medium"}, levels) == ({"claims": "medium"}, True)
    assert parse_effort_workloads({"claims": "minimal"}, levels) == (None, False)
    assert parse_effort_workloads({"claims": "huge"}, levels) == (None, False)
    assert parse_effort_workloads({"Claims": "low"}, levels) == (None, False)
    assert parse_effort_workloads([("claims", "low")], levels) == (None, False)


def test_constants():
    assert EFFORT_SOURCES == ("client", "router", "none")
    assert EFFORT_ARMS == ("treatment", "control")
    assert UNCAPPED_MAX == "medium"
    assert set(EFFORT_REASONS) == {
        "risk_floor", "cloud_candidate", "undeclared", "no_entry",
        "level_not_declared", "quality_floor", "sample_out", "workload_table",
        "default", "uncapped_clamp", "escalated", "mode_off"}
    assert len(EFFORT_REASONS) == 12


def test_level_rank_follows_sdk_order():
    assert level_rank("none") == 0
    assert level_rank("low") < level_rank("medium") < level_rank("high") < level_rank("max")
