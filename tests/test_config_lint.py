import copy
import pytest

from app.config.lint import ConfigLintError, enforce, lint_settings
from app.config.loader import load_settings
from app.config.schema import SignalsCfg


def test_current_config_is_clean():
    assert lint_settings(load_settings()) == []


def test_provider_drift_is_caught():
    s = load_settings()
    s = copy.deepcopy(s)
    s.routing.model_pool[0].provider = "on_prem"  # drifted spelling
    errs = lint_settings(s)
    assert any("PROVIDER_UNDECLARED" in e for e in errs)


def test_enforce_exits_on_violation():
    s = copy.deepcopy(load_settings())
    s.routing.risk_floors["high"] = "strong"  # nonexistent tier
    with pytest.raises(SystemExit):
        enforce(s)


def test_bad_tenant_residency_is_caught():
    s = copy.deepcopy(load_settings())
    s.policy.tenants["hospital"].default_residency = "on_prem_only"
    assert any("RESIDENCY_UNKNOWN" in e for e in lint_settings(s))


def test_bad_rule_residency_is_caught():
    s = copy.deepcopy(load_settings())
    s.policy.sensitivity_rules[0].residency = "onpremonly"
    assert any("RESIDENCY_UNKNOWN" in e for e in lint_settings(s))


def test_lint_rejects_ccr_telemetry_export():
    s = copy.deepcopy(load_settings())
    s.serving.context_optimization.ccr.export_to_telemetry = True
    with pytest.raises(ConfigLintError, match="export_to_telemetry"):
        enforce(s)


def test_lint_rejects_ccr_residency_drift():
    s = copy.deepcopy(load_settings())
    s.serving.context_optimization.ccr.residency = "cloud_ok"
    with pytest.raises(ConfigLintError, match="residency"):
        enforce(s)


def test_pool_model_without_price_is_caught():
    s = copy.deepcopy(load_settings())
    s.routing.model_pool.append(
        s.routing.model_pool[0].model_copy(update={"name": "no-such-price-row"}))
    errs = lint_settings(s)
    assert any("POOL_MODEL_NO_PRICE" in e and "no-such-price-row" in e for e in errs)


def test_empty_onprem_tier_boots_clean():
    # No built-in on-prem pool member any more (onboarded at runtime) — an
    # empty on-prem tier must not trip TIER_HAS_NO_MEMBER (that check is gone)
    # or any other lint violation.
    s = load_settings()
    assert not any(c.provider == "onprem" for c in s.routing.model_pool)
    assert lint_settings(s) == []


def test_tier_quality_missing_tier_flags():
    s = copy.deepcopy(load_settings())
    s.routing.tier_quality.pop("frontier")
    assert any("TIER_QUALITY_MISSING" in e for e in lint_settings(s))


def test_tier_quality_out_of_range_flags():
    s = copy.deepcopy(load_settings())
    s.routing.tier_quality["mid"] = 1.5
    assert any("TIER_QUALITY_OUT_OF_RANGE" in e for e in lint_settings(s))


def test_pool_quality_out_of_range_flags():
    s = copy.deepcopy(load_settings())
    s.routing.model_pool[0].quality = 2.0
    assert any("POOL_QUALITY_OUT_OF_RANGE" in e for e in lint_settings(s))


def test_lint_rejects_memory_telemetry_export():
    s = copy.deepcopy(load_settings())
    s.serving.memory.enabled = True
    s.serving.memory.export_to_telemetry = True
    with pytest.raises(ConfigLintError, match="export_to_telemetry"):
        enforce(s)


def test_lint_rejects_memory_residency_drift():
    s = copy.deepcopy(load_settings())
    s.serving.memory.enabled = True
    s.serving.memory.residency = "cloud_ok"
    with pytest.raises(ConfigLintError, match="residency"):
        enforce(s)


def test_lint_rejects_memory_nonpositive_ttl():
    s = copy.deepcopy(load_settings())
    s.serving.memory.enabled = True
    s.serving.memory.ttl_hours = 0
    with pytest.raises(ConfigLintError, match="ttl_hours"):
        enforce(s)


def test_memory_disabled_skips_guards():
    # memory.enabled False -- a would-be-violating residency/export/ttl must
    # NOT trip the lint (mirrors CCR's disabled-skips-guards posture).
    s = copy.deepcopy(load_settings())
    assert s.serving.memory.enabled is False
    s.serving.memory.residency = "cloud_ok"
    s.serving.memory.export_to_telemetry = True
    s.serving.memory.ttl_hours = 0
    enforce(s)  # must not raise


def test_lint_rejects_bad_default_policy_mode():
    # A typo in the deployment-wide protection posture must be a NAMED boot
    # failure, not a silent resolve-to-not-passthrough.
    s = copy.deepcopy(load_settings())
    s.serving.default_policy_mode = "passthru"
    with pytest.raises(ConfigLintError, match="default_policy_mode"):
        enforce(s)


def test_lint_accepts_passthrough_default_policy_mode():
    s = copy.deepcopy(load_settings())
    s.serving.default_policy_mode = "passthrough"
    enforce(s)  # must not raise -- both POLICY_MODES values are legal


def test_missing_default_estimated_output_tokens_is_a_boot_failure():
    s = copy.deepcopy(load_settings())
    del s.policy.budgets["default_estimated_output_tokens"]
    errs = lint_settings(s)
    assert any("default_estimated_output_tokens" in e for e in errs), errs
    with pytest.raises(SystemExit):
        enforce(s)


# --- P1b: endpoint data-handling declarations (design §7) --------------------
# region has NO enum (customer vocabulary, normalized to lowercase — never
# linted as invalid). prompt_retention and accepts_raw_sensitive DO have a
# fixed enum, and a value outside it must fail the boot with a named
# violation, on either a serving.yaml providers.<name> default or a
# routing.yaml model_pool entry.

def test_provider_prompt_retention_bad_value_is_a_boot_failure():
    s = copy.deepcopy(load_settings())
    s.serving.providers["azure"].prompt_retention = "sometimes"
    errs = lint_settings(s)
    assert any("PROVIDER_PROMPT_RETENTION_UNKNOWN" in e and "azure" in e
               for e in errs), errs
    with pytest.raises(SystemExit):
        enforce(s)


def test_provider_raw_sensitive_bad_value_is_a_boot_failure():
    s = copy.deepcopy(load_settings())
    s.serving.providers["azure"].accepts_raw_sensitive = "sometimes"
    errs = lint_settings(s)
    assert any("PROVIDER_RAW_SENSITIVE_UNKNOWN" in e and "azure" in e
               for e in errs), errs
    with pytest.raises(SystemExit):
        enforce(s)


def test_pool_prompt_retention_bad_value_is_a_boot_failure():
    s = copy.deepcopy(load_settings())
    victim = s.routing.model_pool[0]
    victim.prompt_retention = "sometimes"
    errs = lint_settings(s)
    assert any("POOL_PROMPT_RETENTION_UNKNOWN" in e and victim.name in e
               for e in errs), errs
    with pytest.raises(SystemExit):
        enforce(s)


def test_pool_raw_sensitive_bad_value_is_a_boot_failure():
    s = copy.deepcopy(load_settings())
    victim = s.routing.model_pool[0]
    victim.accepts_raw_sensitive = "sometimes"
    errs = lint_settings(s)
    assert any("POOL_RAW_SENSITIVE_UNKNOWN" in e and victim.name in e
               for e in errs), errs
    with pytest.raises(SystemExit):
        enforce(s)


def test_region_is_not_linted_as_an_enum():
    # Regions are customer vocabulary (design §2) -- an unrecognised token is
    # never a lint violation, on either source.
    s = copy.deepcopy(load_settings())
    s.serving.providers["azure"].region = "narnia"
    s.routing.model_pool[0].region = "mordor"
    assert lint_settings(s) == []


def test_data_handling_valid_values_boot_clean():
    s = copy.deepcopy(load_settings())
    s.serving.providers["azure"].prompt_retention = "none"
    s.serving.providers["azure"].accepts_raw_sensitive = "true"
    s.routing.model_pool[0].prompt_retention = "retained"
    s.routing.model_pool[0].accepts_raw_sensitive = "false"
    assert lint_settings(s) == []


def test_data_handling_values_are_case_insensitive():
    # `ModelRegistry._resolve_data_handling`/`_declared` lowercase-strip at
    # read time -- the lint must accept what they will accept.
    s = copy.deepcopy(load_settings())
    s.serving.providers["azure"].prompt_retention = "NONE"
    s.serving.providers["azure"].accepts_raw_sensitive = " True "
    assert lint_settings(s) == []


def test_lint_rejects_a_tier_missing_from_tier_latency_ms():
    s = copy.deepcopy(load_settings())
    s.routing.signals.tier_latency_ms.pop("frontier")
    assert any(e.startswith("TIER_LATENCY_MISSING") for e in lint_settings(s))


def test_lint_rejects_a_nonpositive_tier_latency_ms():
    s = copy.deepcopy(load_settings())
    s.routing.signals.tier_latency_ms["mid"] = 0
    assert any(e.startswith("TIER_LATENCY_NOT_POSITIVE") for e in lint_settings(s))


def test_lint_rejects_a_nonpositive_latency_scale_ms():
    # `latency_scale_ms: 0` passes every other check and then ZeroDivisionErrors
    # on the first scored request (DefaultRoutingStrategy.rank divides by it) --
    # the lint must catch it at boot, not at request time.
    s = copy.deepcopy(load_settings())
    s.routing.signals.latency_scale_ms = 0.0
    assert any(e.startswith("LATENCY_SCALE_NOT_POSITIVE") for e in lint_settings(s))
    with pytest.raises(SystemExit):
        enforce(s)


def test_lint_rejects_weights_with_no_availability():
    s = copy.deepcopy(load_settings())
    s.routing.weights.pop("availability")
    assert any(e.startswith("WEIGHT_MISSING") for e in lint_settings(s))


# --- Signals writer knobs (observation log, task 1) -------------------------

def _lint_with_signals(**overrides):
    """Helper to test signals config knobs: mirror existing test construction."""
    s = copy.deepcopy(load_settings())
    for k, v in overrides.items():
        setattr(s.routing.signals, k, v)
    return lint_settings(s)


@pytest.mark.parametrize("field,value,code", [
    ("flush_interval_s", 0.0, "SIGNALS_FLUSH_INTERVAL_NOT_POSITIVE"),
    ("flush_interval_s", -1.0, "SIGNALS_FLUSH_INTERVAL_NOT_POSITIVE"),
    ("max_buffer", 0, "SIGNALS_MAX_BUFFER_NOT_POSITIVE"),
    ("max_seed_obs_per_model", 0, "SIGNALS_MAX_SEED_OBS_NOT_POSITIVE"),
])
def test_signals_writer_knobs_must_be_positive(field, value, code):
    errs = _lint_with_signals(**{field: value})
    assert any(e.startswith(code) for e in errs)


def test_signals_writer_knob_defaults_pass_lint():
    errs = _lint_with_signals()
    assert not [e for e in errs if e.startswith("SIGNALS_")]


def test_signals_writer_knob_defaults():
    c = SignalsCfg()
    assert (c.flush_interval_s, c.max_buffer, c.max_seed_obs_per_model) == (5.0, 10000, 200)


# --- Step-7 circuit breaker config (routing.yaml `breaker`) -----------------

from app.config.schema import BreakerCfg


def test_breaker_config_loads_with_shipped_values():
    b = load_settings().routing.breaker
    assert b == BreakerCfg(enabled=True, failure_threshold=3, cooldown_s=30.0,
                           max_cooldown_s=300.0)


@pytest.mark.parametrize("field,value,code", [
    ("failure_threshold", 0, "BREAKER_THRESHOLD_NOT_POSITIVE"),
    ("cooldown_s", 0, "BREAKER_COOLDOWN_NOT_POSITIVE"),
    ("max_cooldown_s", 10, "BREAKER_MAX_COOLDOWN_BELOW_COOLDOWN"),
])
def test_bad_breaker_values_are_caught(field, value, code):
    s = copy.deepcopy(load_settings())
    setattr(s.routing.breaker, field, value)
    assert any(code in e for e in lint_settings(s))


# --- P2b-2 routing outcome records (serving.yaml `outcomes`) ---------------

def test_outcomes_config_loads_with_shipped_values():
    o = load_settings().serving.outcomes
    assert o.enabled is True
    assert o.retention_days == 90


def test_outcomes_nonpositive_retention_is_caught():
    s = copy.deepcopy(load_settings())
    s.serving.outcomes.retention_days = 0
    assert any(e.startswith("OUTCOMES_RETENTION_NOT_POSITIVE")
              for e in lint_settings(s))


# --- P2b-3 offline quality calibration (routing.yaml `quality_refresh_s`) --

def test_quality_refresh_s_default_and_shipped_value():
    assert load_settings().routing.quality_refresh_s == 60.0


@pytest.mark.parametrize("value", [0, 0.0, -1])
def test_quality_refresh_nonpositive_is_caught(value):
    s = copy.deepcopy(load_settings())
    s.routing.quality_refresh_s = value
    assert any(e.startswith("QUALITY_REFRESH_NOT_POSITIVE") for e in lint_settings(s))
    with pytest.raises(SystemExit):
        enforce(s)


# --- B80 quality_floors ----------------------------------------------------

def test_quality_floor_mode_unknown_is_named():
    s = copy.deepcopy(load_settings())
    s.routing.quality_floors.mode = "on"
    assert any(e.startswith("QUALITY_FLOOR_MODE_UNKNOWN") for e in lint_settings(s))


@pytest.mark.parametrize("value", [0.0, 1.5, float("nan")])
def test_quality_floor_out_of_range_is_named(value):
    s = copy.deepcopy(load_settings())
    s.routing.quality_floors.workloads = {"claims": value}
    errs = lint_settings(s)
    assert any(e.startswith("QUALITY_FLOOR_OUT_OF_RANGE claims") for e in errs)


@pytest.mark.parametrize("key", ["Claims", "a b"])
def test_quality_floor_workload_invalid_is_named(key):
    s = copy.deepcopy(load_settings())
    s.routing.quality_floors.workloads = {key: 0.8}
    assert any(e.startswith(f"QUALITY_FLOOR_WORKLOAD_INVALID {key}")
               for e in lint_settings(s))


def test_default_routing_yaml_has_quality_floors_off():
    qf = load_settings().routing.quality_floors
    assert qf.mode == "off" and qf.workloads == {}


def test_quality_floor_mode_yaml_bare_off_means_off():
    from app.config.schema import QualityFloorsCfg
    s = copy.deepcopy(load_settings())
    s.routing.quality_floors = QualityFloorsCfg(mode=False)
    assert s.routing.quality_floors.mode == "off"
    assert not any(e.startswith("QUALITY_FLOOR_") for e in lint_settings(s))


def test_quality_floor_mode_yaml_bare_on_is_named():
    from app.config.schema import QualityFloorsCfg
    s = copy.deepcopy(load_settings())
    s.routing.quality_floors = QualityFloorsCfg(mode=True)
    assert any(e.startswith("QUALITY_FLOOR_MODE_UNKNOWN on") for e in lint_settings(s))


# --- B81 step 2a reasoning_effort_routing ----------------------------------

def _effort_errs(**cfg):
    from app.config.schema import ReasoningEffortRoutingCfg
    s = copy.deepcopy(load_settings())
    s.routing.reasoning_effort_routing = ReasoningEffortRoutingCfg(**cfg)
    return lint_settings(s)


def test_shipped_reasoning_effort_routing_is_off_and_clean():
    s = load_settings()
    assert s.routing.reasoning_effort_routing.mode == "off"
    assert not any(e.startswith("REASONING_EFFORT_") for e in lint_settings(s))


def test_reasoning_effort_mode_unknown_is_named():
    assert any(e.startswith("REASONING_EFFORT_ROUTING_MODE_UNKNOWN on")
               for e in _effort_errs(mode="on"))


def test_reasoning_effort_mode_yaml_bools():
    from app.config.schema import ReasoningEffortRoutingCfg
    assert ReasoningEffortRoutingCfg(mode=False).mode == "off"
    assert ReasoningEffortRoutingCfg(mode=True).mode == "on"


def test_reasoning_effort_level_unknown_in_range_is_named():
    errs = _effort_errs(levels={"min": "low", "max": "huge"})
    assert any(e.startswith("REASONING_EFFORT_LEVEL_UNKNOWN") and "huge" in e for e in errs)
    # Range checks are skipped once a level is unknown.
    assert not any(e.startswith(("REASONING_EFFORT_RANGE_INVERTED",
                                 "REASONING_EFFORT_OUT_OF_RANGE")) for e in errs)


def test_reasoning_effort_level_unknown_in_table_is_named():
    errs = _effort_errs(workloads={"extraction": "huge"})
    assert any(e.startswith("REASONING_EFFORT_LEVEL_UNKNOWN") and "huge" in e for e in errs)
    assert not any(e.startswith("REASONING_EFFORT_OUT_OF_RANGE") for e in errs)


def test_reasoning_effort_range_inverted_is_named():
    assert any(e.startswith("REASONING_EFFORT_RANGE_INVERTED")
               for e in _effort_errs(levels={"min": "high", "max": "low"}))


def test_reasoning_effort_table_level_out_of_range_is_named():
    assert any(e.startswith("REASONING_EFFORT_OUT_OF_RANGE extraction xhigh")
               for e in _effort_errs(workloads={"extraction": "xhigh"}))


def test_reasoning_effort_default_out_of_range_is_named():
    assert any(e.startswith("REASONING_EFFORT_OUT_OF_RANGE default minimal")
               for e in _effort_errs(default="minimal"))


def test_reasoning_effort_workload_invalid_is_named():
    assert any(e.startswith("REASONING_EFFORT_WORKLOAD_INVALID Extraction!")
               for e in _effort_errs(workloads={"Extraction!": "low"}))


def test_reasoning_effort_valid_block_lints_clean():
    errs = _effort_errs(mode="enforce", levels={"min": "none", "max": "xhigh"},
                        default="medium",
                        workloads={"extraction": "none", "claims": "xhigh"},
                        escalate_effort_first=True)
    assert not any(e.startswith("REASONING_EFFORT_") for e in errs)


def test_block_is_owned_by_routing(tmp_path):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r.update(
        reasoning_effort_routing={"mode": "shadow"})})
    hit = [e for e in lint_settings(load_settings(d)) if "CONCERN_IN_WRONG_FILE" in e]
    assert hit and "reasoning_effort_routing" in hit[0] and "routing.yaml" in hit[0]


# --- B90: risk-class names ---------------------------------------------------

def test_risk_floor_unknown_class_is_caught():
    s = copy.deepcopy(load_settings())
    s.routing.risk_floors["critical"] = "frontier"
    assert any("RISK_FLOOR_CLASS_UNKNOWN" in e and "critical" in e
               for e in lint_settings(s))


def test_risk_floor_missing_class_is_caught():
    s = copy.deepcopy(load_settings())
    del s.routing.risk_floors["medium"]
    assert any("RISK_FLOOR_CLASS_MISSING" in e and "medium" in e
               for e in lint_settings(s))


def test_rule_unknown_risk_class_is_caught():
    s = copy.deepcopy(load_settings())
    s.policy.sensitivity_rules[0].risk_class = "critical"
    assert any("RULE_RISK_CLASS_UNKNOWN" in e and "critical" in e
               for e in lint_settings(s))


# --- B91: canonical values and one owner per concern -------------------------

def test_onprem_provider_must_be_declared():
    s = copy.deepcopy(load_settings())
    s.serving.providers["on-prem"] = s.serving.providers.pop("onprem")
    errs = lint_settings(s)
    assert any("ONPREM_PROVIDER_MISSING" in e for e in errs)


def test_tier_set_extra_and_missing_are_named():
    s = copy.deepcopy(load_settings())
    s.routing.tiers = ["cheap", "mid", "strong"]
    errs = [e for e in lint_settings(s) if "TIER_SET_NONCANONICAL" in e]
    assert errs and "strong" in errs[0] and "frontier" in errs[0]


def test_sensitivity_enum_must_be_canonical():
    s = copy.deepcopy(load_settings())
    s.policy.sensitivity_scale = ["public", "internal", "secret"]
    assert any("SENSITIVITY_ENUM_NONCANONICAL" in e for e in lint_settings(s))


def _config_copy(tmp_path, edits):
    import shutil
    import yaml
    d = tmp_path / "cfg"
    shutil.copytree("config", d)
    for name, fn in edits.items():
        p = d / name
        raw = yaml.safe_load(p.read_text())
        fn(raw)
        p.write_text(yaml.safe_dump(raw))
    return str(d)


def test_key_in_wrong_file_is_a_failure(tmp_path):
    d = _config_copy(tmp_path, {"routing.yaml": lambda r: r.update(budgets={"x": 1.0})})
    errs = lint_settings(load_settings(d))
    hit = [e for e in errs if "CONCERN_IN_WRONG_FILE" in e]
    assert hit and "budgets" in hit[0] and "routing.yaml" in hit[0] and "policy.yaml" in hit[0]


def test_unknown_key_warns_but_does_not_fail(tmp_path, caplog):
    import logging
    d = _config_copy(tmp_path, {"policy.yaml": lambda r: r.update(fail_closed=True)})
    with caplog.at_level(logging.WARNING, logger="app.config.lint"):
        errs = lint_settings(load_settings(d))
    assert errs == []
    assert any("UNKNOWN_CONFIG_KEY" in r.message and "fail_closed" in r.message
               for r in caplog.records)


def test_flattened_serving_field_at_top_level_warns(tmp_path, caplog):
    # The loader reads pii_detection only from serving.yaml's `policy:` section,
    # so a top-level copy is ignored and must be reported, not pass silently.
    import logging
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r.update(pii_detection="off")})
    with caplog.at_level(logging.WARNING, logger="app.config.lint"):
        errs = lint_settings(load_settings(d))
    assert errs == []
    assert any("UNKNOWN_CONFIG_KEY" in r.message and "pii_detection" in r.message
               for r in caplog.records)


def test_shipped_config_has_no_unknown_keys(caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="app.config.lint"):
        assert lint_settings(load_settings()) == []
    assert not [r for r in caplog.records if "UNKNOWN_CONFIG_KEY" in r.message]


def test_overlay_keys_are_checked_after_merge(tmp_path, monkeypatch):
    import yaml
    ov = tmp_path / "ov"
    ov.mkdir()
    (ov / "pricing.yaml").write_text(yaml.safe_dump({"tiers": ["cheap"]}))
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(ov))
    errs = lint_settings(load_settings())
    assert any("CONCERN_IN_WRONG_FILE" in e and "tiers" in e and "routing.yaml" in e
               for e in errs)


def test_overlay_valid_addition_still_lints_clean(monkeypatch):
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", "deploy/dgx_lab/config-overlay")
    s = load_settings()  # overlay merge path intact
    assert lint_settings(s) == []
    assert s.config_keys  # the ownership check actually ran on the merged keys


def test_every_serving_field_is_a_yaml_section_or_flattened():
    # A ServingCfg field the loader reads from serving.yaml's `policy:`/`server:`
    # sections (or from env) must be listed in _SERVING_FLATTENED, or a copy of
    # it written at the TOP level would pass the ownership check silently.
    import yaml
    from app.config.lint import _SERVING_FLATTENED
    from app.config.schema import ServingCfg
    top = set(yaml.safe_load(open("config/serving.yaml")))
    stray = set(ServingCfg.model_fields) - top - _SERVING_FLATTENED
    assert not stray, f"add to _SERVING_FLATTENED or serving.yaml: {sorted(stray)}"


@pytest.mark.parametrize("key,bad", [
    ("content_guard_timeout_ms", 99), ("content_guard_timeout_ms", 30001),
    ("content_guard_max_scan_chars", 999), ("content_guard_max_scan_chars", 200001),
    ("content_guard_max_chunks", 0), ("content_guard_max_chunks", 65),
])
def test_content_guard_limits_out_of_range(tmp_path, key, bad):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r["policy"].update({key: bad})})
    errs = lint_settings(load_settings(d))
    hit = [e for e in errs if e.startswith("CONTENT_GUARD_LIMIT_OUT_OF_RANGE")]
    assert hit and key in hit[0]


def test_content_guard_keys_flattened(tmp_path, caplog):
    import logging
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r.update(content_guard_timeout_ms=500)})
    with caplog.at_level(logging.WARNING, logger="app.config.lint"):
        errs = lint_settings(load_settings(d))
    assert errs == []
    assert any("UNKNOWN_CONFIG_KEY" in r.message and "content_guard_timeout_ms" in r.message
               for r in caplog.records)


@pytest.mark.parametrize("bad", [True, 2.9, "fast"])
def test_content_guard_non_integer_yaml_is_named_violation(tmp_path, bad):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r["policy"].update(
        content_guard_max_chunks=bad)})
    errs = lint_settings(load_settings(d))
    assert any(e.startswith("CONTENT_GUARD_LIMIT_OUT_OF_RANGE") and "max_chunks" in e
               for e in errs)


def test_content_guard_non_numeric_env_is_named_violation(monkeypatch):
    monkeypatch.setenv("SP_CONTENT_GUARD_TIMEOUT_MS", "abc")
    errs = lint_settings(load_settings())
    assert any(e.startswith("CONTENT_GUARD_LIMIT_OUT_OF_RANGE") and "timeout_ms" in e
               for e in errs)


# ---- B132: content guard circuit breaker limits -------------------------------

def _guard_breaker(**over):
    base = {"enabled": True, "failure_threshold": 3, "cooldown_s": 30,
            "max_cooldown_s": 300}
    base.update(over)
    return base


def test_content_guard_breaker_defaults_lint_clean(tmp_path):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r["policy"].update(
        content_guard_breaker=_guard_breaker())})
    assert lint_settings(load_settings(d)) == []


def test_content_guard_breaker_absent_defaults(tmp_path):
    from app.config.schema import BreakerCfg
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r["policy"].pop(
        "content_guard_breaker", None)})
    s = load_settings(d)
    assert lint_settings(s) == []
    assert s.serving.content_guard_breaker == BreakerCfg()


@pytest.mark.parametrize("over,field", [
    ({"failure_threshold": 0}, "failure_threshold"),
    ({"failure_threshold": 101}, "failure_threshold"),
    ({"failure_threshold": "three"}, "failure_threshold"),
    ({"failure_threshold": True}, "failure_threshold"),
    ({"cooldown_s": 0}, "cooldown_s"),
    ({"cooldown_s": 3601}, "cooldown_s"),
    ({"cooldown_s": "abc"}, "cooldown_s"),
    ({"max_cooldown_s": 29}, "max_cooldown_s"),
    ({"max_cooldown_s": 86401, "cooldown_s": 30}, "max_cooldown_s"),
    ({"max_cooldown_s": None}, "max_cooldown_s"),
    ({"enabled": "yes"}, "enabled"),
])
def test_content_guard_breaker_out_of_range(tmp_path, over, field):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r["policy"].update(
        content_guard_breaker=_guard_breaker(**over))})
    errs = lint_settings(load_settings(d))
    hit = [e for e in errs if e.startswith("CONTENT_GUARD_LIMIT_OUT_OF_RANGE")]
    assert hit and f"content_guard_breaker.{field}" in hit[0], errs


def test_content_guard_breaker_not_a_mapping(tmp_path):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r["policy"].update(
        content_guard_breaker="on")})
    errs = lint_settings(load_settings(d))
    assert any(e.startswith("CONTENT_GUARD_LIMIT_OUT_OF_RANGE")
               and "content_guard_breaker" in e for e in errs), errs


def test_content_guard_breaker_unknown_key_is_named(tmp_path):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r["policy"].update(
        content_guard_breaker=_guard_breaker(cooldown=5))})
    errs = lint_settings(load_settings(d))
    assert any(e.startswith("CONTENT_GUARD_LIMIT_OUT_OF_RANGE")
               and "content_guard_breaker" in e for e in errs), errs


def test_content_guard_cooldown_below_twice_timeout_is_rejected(tmp_path):
    def mut(r):
        r["policy"].update(content_guard_timeout_ms=2000,
                           content_guard_breaker=_guard_breaker(cooldown_s=3))
    d = _config_copy(tmp_path, {"serving.yaml": mut})
    hit = [e for e in lint_settings(load_settings(d))
           if e.startswith("CONTENT_GUARD_LIMIT_OUT_OF_RANGE")]
    assert hit and "cooldown_s" in hit[0] and "2000" in hit[0], hit


def test_content_guard_cooldown_at_twice_timeout_is_ok(tmp_path):
    def mut(r):
        r["policy"].update(content_guard_timeout_ms=2000,
                           content_guard_breaker=_guard_breaker(cooldown_s=4))
    d = _config_copy(tmp_path, {"serving.yaml": mut})
    assert lint_settings(load_settings(d)) == []
