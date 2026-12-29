import hashlib
import json
import os
import re
from pathlib import Path

import yaml

from app.config.schema import (
    BypassCfg, CCRCfg, ContextOptimizationCfg, DetectorExecutorCfg, LangfuseCfg, MemoryCfg,
    ModelLivenessCfg,
    ObservabilityCfg, PolicyCfg, PricingCfg, RoutingCfg, SemanticCacheCfg,
    ServingCfg, Settings,
)
from app.policy.enums import TOOL_ARGS_BAR_TYPES_DEFAULT
from app.prompts.store import prompt_version, resolve_active

_ENV_PAT = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}")


def _detector_executor_cfg(raw) -> DetectorExecutorCfg:
    """serving.yaml `detector_executor` (B119). A missing or non-mapping
    block keeps the defaults for what it does not say; a non-mapping block is
    passed through as `max_queued` so the lint names it rather than the boot
    silently ignoring it."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return DetectorExecutorCfg(max_queued=raw)
    cfg = DetectorExecutorCfg(**raw)   # unknown keys kept for the lint
    return cfg.model_copy(update={"max_queued": _env_or_raw(
        "SP_DETECTOR_MAX_QUEUED", cfg.max_queued)})


def _model_liveness_cfg(raw) -> ModelLivenessCfg:
    """serving.yaml `model_liveness` (B156). A missing block keeps the
    defaults; a non-mapping block is passed through as `enabled` so the lint
    names it rather than the boot silently ignoring it.
    SP_MODEL_LIVENESS_ENABLED (`true | false`) overrides `enabled`."""
    if raw is None:
        cfg = ModelLivenessCfg()
    elif not isinstance(raw, dict):
        cfg = ModelLivenessCfg(enabled=raw)
    else:
        cfg = ModelLivenessCfg(**raw)   # unknown keys kept for the lint
    env = os.environ.get("SP_MODEL_LIVENESS_ENABLED")
    if env is not None:
        flag = env.strip().lower()
        cfg = cfg.model_copy(update={"enabled": {"true": True, "false": False}.get(
            flag, env)})   # garbage stays raw for the lint to name
    return cfg


def _env_or_raw(name: str, yaml_value):
    """An env override parsed as an int, else the raw string (garbage stays
    garbage); with no env var, the raw YAML value untouched. The config lint
    reports a non-integer by name rather than the load crashing."""
    raw = os.environ.get(name)
    if raw is None:
        return yaml_value
    try:
        return int(raw.strip())
    except ValueError:
        return raw


def _float_or_nan(v) -> float:
    """A number, or NaN when `v` does not parse -- left for the config lint to
    report by name rather than crashing the load."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return float("nan")


def _expand_env(value: str) -> str:
    def repl(m: re.Match) -> str:
        return os.environ.get(m.group(1), m.group(2) or "")
    return _ENV_PAT.sub(repl, value)


def _overlay(base, over):
    """Merge a deployment overlay onto a shipped config value. Mappings merge
    key by key; a list whose items are all named mappings (`model_pool`) merges
    by `name`, an overlay entry replacing the shipped one of that name and new
    names appended; anything else is replaced by the overlay's value."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = _overlay(base[k], v) if k in base else v
        return out
    named = lambda xs: isinstance(xs, list) and all(  # noqa: E731
        isinstance(x, dict) and "name" in x for x in xs)
    if named(base) and named(over) and over:
        merged = {x["name"]: x for x in base}
        for x in over:
            merged[x["name"]] = _overlay(merged[x["name"]], x) if x["name"] in merged else x
        return list(merged.values())
    return over


def _read(config_dir: str, name: str) -> dict:
    """Read one shipped config file, then merge the same-named file from
    `SP_CONFIG_OVERLAY_DIR` over it if there is one. The overlay is how a
    deployment adds what is specific to it -- a cloud provider, its pool
    entries and their prices -- without carrying a full copy of the shipped
    file. The cross-file lint runs on the merged result, and the routing
    policy version is hashed from it, so an overlay can neither skip a check
    nor change routing without changing the version."""
    raw = yaml.safe_load(Path(config_dir, name).read_text()) or {}
    overlay_dir = os.environ.get("SP_CONFIG_OVERLAY_DIR")
    if overlay_dir and Path(overlay_dir, name).is_file():
        raw = _overlay(raw, yaml.safe_load(Path(overlay_dir, name).read_text()) or {})
    return raw


def read_config_file(config_dir: str, name: str) -> dict:
    """One config file as a boot reads it: the shipped file under
    `config_dir`, with the same-named file from `SP_CONFIG_OVERLAY_DIR`
    merged over it when there is one. The public form of `_read`, for code
    outside the loader that must see exactly what a boot loads (the bench's
    baseline overlay, B67 item 6)."""
    return _read(config_dir, name)


def _policy_version(routing_raw: dict, pricing_raw: dict) -> str:
    """First 12 hex of sha256 over the canonicalized routing + pricing config.
    Sorted-key JSON makes it stable across boots for identical config and
    change only when a scoring/pool/price value changes."""
    blob = json.dumps({"routing": routing_raw, "pricing": pricing_raw},
                      sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def load_settings(config_dir: str = "config") -> Settings:
    serving_raw = _read(config_dir, "serving.yaml")
    routing_raw = _read(config_dir, "routing.yaml")
    policy_raw = _read(config_dir, "policy.yaml")
    pricing_raw = _read(config_dir, "pricing.yaml")

    lf_raw = serving_raw["observability"]["langfuse"]
    observability = ObservabilityCfg(
        langfuse=LangfuseCfg(
            enabled=lf_raw["enabled"],
            host=_expand_env(str(lf_raw["host"])),
            redact_on_export=lf_raw["redact_on_export"],
            # SP_CAPTURE_IO overrides observability.langfuse.capture_io — same
            # env-override pattern as SP_PII_DETECTION below, so eval capture
            # can be flipped per-deploy without editing the YAML.
            capture_io=os.environ.get(
                "SP_CAPTURE_IO",
                _expand_env(str(lf_raw.get("capture_io", "off")))).strip().lower(),
            project_id=os.environ.get(
                "LANGFUSE_PROJECT_ID",
                _expand_env(str(lf_raw.get("project_id", "demo-project")))),
            public_host=(os.environ.get("LANGFUSE_PUBLIC_URL")
                         or (_expand_env(str(lf_raw["public_host"]))
                             if lf_raw.get("public_host") else None) or None),
            public_key=os.environ.get("LANGFUSE_PUBLIC_KEY"),
            secret_key=os.environ.get("LANGFUSE_SECRET_KEY"),
            # B15(c) provisioning switches; absent keys keep the safe defaults.
            # Passed through unconverted: Pydantic's bool parsing refuses a
            # value like "maybe" at boot instead of reading it as True.
            provision_projects=lf_raw.get("provision_projects", False),
            provision_on_create=lf_raw.get("provision_on_create", False),
            org_public_key_env=str(lf_raw.get(
                "org_public_key_env", "LANGFUSE_ORG_PUBLIC_KEY")),
            org_secret_key_env=str(lf_raw.get(
                "org_secret_key_env", "LANGFUSE_ORG_SECRET_KEY")),
        )
    )

    co_raw = serving_raw["context_optimization"]
    # SP_CONTEXT_OPT=on/off overrides context_optimization.enabled — same
    # env-override pattern as SP_PII_DETECTION/SP_CAPTURE_IO above. Used by
    # scripts/smoke-compression.sh to toggle Headroom on/off across two boots
    # without editing config/serving.yaml.
    _co_opt_env = os.environ.get("SP_CONTEXT_OPT")
    co_enabled = (
        co_raw["enabled"] if _co_opt_env is None
        else _co_opt_env.strip().lower() in ("on", "true", "1", "yes")
    )
    # SP_ALLOW_APP_PII_DOWNGRADE overrides policy.allow_app_pii_downgrade — same
    # env-override pattern as SP_PII_DETECTION/SP_CONTEXT_OPT above. Defaults to
    # true (matches config/serving.yaml) if absent from both env and YAML.
    _allow_pii_dg_env = os.environ.get("SP_ALLOW_APP_PII_DOWNGRADE")
    allow_app_pii_downgrade = (
        bool(serving_raw["policy"].get("allow_app_pii_downgrade", True))
        if _allow_pii_dg_env is None
        else _allow_pii_dg_env.strip().lower() in ("on", "true", "1", "yes")
    )
    # SP_ALLOW_APP_PASSTHROUGH overrides policy.allow_app_passthrough — same
    # env-override pattern (and same deployment-ceiling role) as
    # SP_ALLOW_APP_PII_DOWNGRADE above. Defaults to true (matches
    # config/serving.yaml) if absent from both env and YAML, so a mounted
    # serving.yaml predating this feature still boots.
    _allow_passthrough_env = os.environ.get("SP_ALLOW_APP_PASSTHROUGH")
    allow_app_passthrough = (
        bool(serving_raw["policy"].get("allow_app_passthrough", True))
        if _allow_passthrough_env is None
        else _allow_passthrough_env.strip().lower() in ("on", "true", "1", "yes")
    )
    # Feature 5 (Task 1) — memory.enabled. SP_MEMORY overrides serving.yaml's
    # memory.enabled — same env-override pattern as SP_CONTEXT_OPT above.
    # Substrate only: this cfg is surfaced but nothing constructs/uses a
    # store yet (Task 2 wires it in), so flipping it has no runtime effect.
    mem_raw = serving_raw.get("memory", {})
    _mem_opt_env = os.environ.get("SP_MEMORY")
    mem_enabled = (
        bool(mem_raw.get("enabled", False)) if _mem_opt_env is None
        else _mem_opt_env.strip().lower() in ("on", "true", "1", "yes")
    )
    memory = MemoryCfg(
        enabled=mem_enabled,
        residency=mem_raw.get("residency", "local_only"),
        ttl_hours=mem_raw.get("ttl_hours", 24),
        export_to_telemetry=mem_raw.get("export_to_telemetry", False),
        max_recall=mem_raw.get("max_recall", 3),
        min_tokens=mem_raw.get("min_tokens", 0),
        bypass_on=BypassCfg(**mem_raw.get(
            "bypass_on",
            {"high_risk": True, "restricted_sensitivity": True, "user_prompt": False})),
    )


    # Defensive .get() like `memory`/`context_optimization` above: a brand-new
    # default-OFF infra block must be OPTIONAL, or upgrading an existing
    # deployment whose mounted serving.yaml predates this feature (DGX
    # ConfigMap, Helm/HPE serving-config — none ship a semantic_cache: block)
    # would KeyError at boot. Absent block => disabled with schema defaults.
    sc_raw = serving_raw.get("semantic_cache", {})
    # SP_SEMANTIC_CACHE=on/off overrides semantic_cache.enabled — same
    # env-override pattern as SP_CONTEXT_OPT above (feature #6, Task 1).
    _sc_opt_env = os.environ.get("SP_SEMANTIC_CACHE")
    sc_enabled = (
        bool(sc_raw.get("enabled", False)) if _sc_opt_env is None
        else _sc_opt_env.strip().lower() in ("on", "true", "1", "yes")
    )
    # SP_PROVIDER_<NAME>_ENABLED overrides serving.yaml's
    # providers.<name>.enabled -- same env-override pattern as SP_CONTEXT_OPT
    # above, so a deployment can switch a provider on or off without mounting
    # its own serving.yaml. Only the on/off switch: transport and declarations
    # stay the file's.
    providers_raw = {}
    for _pname, _pcfg in serving_raw["providers"].items():
        _penv = os.environ.get(f"SP_PROVIDER_{_pname.upper()}_ENABLED")
        providers_raw[_pname] = (
            _pcfg if _penv is None
            else {**_pcfg, "enabled": _penv.strip().lower() in ("on", "true", "1", "yes")})
    serving = ServingCfg(
        providers=providers_raw,
        pii_detection=os.environ.get(
            "SP_PII_DETECTION", serving_raw["policy"]["pii_detection"]),
        allow_app_pii_downgrade=allow_app_pii_downgrade,
        # SP_DEFAULT_POLICY_MODE overrides policy.default_policy_mode — same
        # env-override pattern as SP_PII_DETECTION above. .get() with the
        # default so an older serving.yaml without the key still boots.
        default_policy_mode=os.environ.get(
            "SP_DEFAULT_POLICY_MODE",
            serving_raw["policy"].get("default_policy_mode", "enforced")),
        allow_app_passthrough=allow_app_passthrough,
        # B69: .get() with the default so an older serving.yaml without the
        # key still boots; the range is the config lint's job.
        tool_args_min_score=serving_raw["policy"].get("tool_args_min_score", 0.5),
        # B122: the risk_min_score ceiling. .get() default (0.0 = axis off)
        # so an older serving.yaml boots; the range is the config lint's job.
        max_risk_min_score=serving_raw["policy"].get("max_risk_min_score", 0.0),
        # Content guard limits: .get() defaults so an older serving.yaml boots;
        # SP_CONTENT_GUARD_* env overrides, the range is the config lint's job.
        content_guard_timeout_ms=_env_or_raw(
            "SP_CONTENT_GUARD_TIMEOUT_MS",
            serving_raw["policy"].get("content_guard_timeout_ms", 2000)),
        content_guard_max_scan_chars=_env_or_raw(
            "SP_CONTENT_GUARD_MAX_SCAN_CHARS",
            serving_raw["policy"].get("content_guard_max_scan_chars", 16000)),
        content_guard_max_chunks=_env_or_raw(
            "SP_CONTENT_GUARD_MAX_CHUNKS",
            serving_raw["policy"].get("content_guard_max_chunks", 8)),
        # B132: absent => BreakerCfg defaults; a malformed value stays raw for
        # the lint to name (schema.breaker_cfg_or_raw).
        content_guard_breaker=serving_raw["policy"].get(
            "content_guard_breaker", {}),
        # B131: the guard ceiling (SP_CONTENT_GUARD_REQUIRED overrides, like
        # SP_ALLOW_APP_PASSTHROUGH), the shared presets and the default
        # preset. .get() defaults so an older serving.yaml boots; values stay
        # raw for the lint to name.
        content_guard_required=os.environ.get(
            "SP_CONTENT_GUARD_REQUIRED",
            serving_raw["policy"].get("content_guard_required", "off")),
        content_guard_presets=(serving_raw["policy"].get("content_guard_presets")
                               if serving_raw["policy"].get("content_guard_presets")
                               is not None else {}),
        content_guard_default_preset=serving_raw["policy"].get(
            "content_guard_default_preset"),
        tool_args_bar_types=serving_raw["policy"].get(
            "tool_args_bar_types", list(TOOL_ARGS_BAR_TYPES_DEFAULT)),
        reject_stream_requests=serving_raw["server"]["reject_stream_requests"],
        stream_keepalive_s=float(serving_raw["server"].get("stream_keepalive_s", 5.0)),
        derive_session_id=bool(serving_raw["server"].get("derive_session_id", True)),
        auth_cache_ttl_s=_float_or_nan(serving_raw["server"].get("auth_cache_ttl_s", 5.0)),
        snapshot_flush_s=_float_or_nan(os.environ.get("SP_SNAPSHOT_FLUSH_S", "1.0")),
        context_optimization=ContextOptimizationCfg(
            enabled=co_enabled,
            mode=co_raw["mode"],
            min_tokens=co_raw["min_tokens"],
            bypass_on=BypassCfg(**co_raw["bypass_on"]),
            ccr=CCRCfg(**co_raw["ccr"]),
            cache_alignment=co_raw["cache_alignment"],
        ),
        memory=memory,
        semantic_cache=SemanticCacheCfg(
            enabled=sc_enabled,
            residency=sc_raw.get("residency", "local_only"),
            ttl_hours=sc_raw.get("ttl_hours", 24),
            export_to_telemetry=sc_raw.get("export_to_telemetry", False),
            max_entries=sc_raw.get("max_entries", 0),
            bypass_on=BypassCfg(**sc_raw.get(
                "bypass_on",
                {"high_risk": True, "restricted_sensitivity": True, "user_prompt": True})),
            embedding=sc_raw.get("embedding", "off"),
        ),
        # B119: absent block => schema defaults; SP_DETECTOR_MAX_QUEUED
        # overrides the bound, garbage stays raw for the lint to name.
        detector_executor=_detector_executor_cfg(
            serving_raw.get("detector_executor")),
        # B156: absent block => schema defaults; values stay raw for the lint.
        model_liveness=_model_liveness_cfg(serving_raw.get("model_liveness")),
        observability=observability,
    )
    routing = RoutingCfg(**routing_raw)
    policy = PolicyCfg(**policy_raw)
    pricing = PricingCfg(**pricing_raw)

    # Feature 3 (DSPy prompt-optimization) Task 1: resolve the managed-prompt
    # pins. A missing/invalid pin must fail the boot (CLAUDE.md rule 5 --
    # fail closed), never a silent skip -- but `load_settings()` itself must
    # never raise for it, or `enforce()` (which reports the NAMED
    # PROMPT_ACTIVE_MISSING/PROMPT_ARTIFACT_INVALID error) would never get a
    # chance to run. So: on ANY resolution failure, defer entirely -- leave
    # `active_prompts` empty and `prompt_version` "" -- and let
    # `app/config/lint.py::lint_settings`/`enforce` re-resolve each pin
    # independently from `routing.prompt_opt` and report the named violation.
    # This is deliberately all-or-nothing (not partial): a bad pin must never
    # let its sibling pins quietly activate either.
    try:
        active_prompts = resolve_active(routing.prompt_opt)
    except (FileNotFoundError, ValueError):
        active_prompts = {}
    pv = prompt_version(active_prompts)

    return Settings(serving=serving, routing=routing, policy=policy, pricing=pricing,
                    routing_policy_version=_policy_version(routing_raw, pricing_raw),
                    prompt_version=pv, active_prompts=active_prompts,
                    config_keys={"serving": sorted(serving_raw),
                                 "routing": sorted(routing_raw),
                                 "policy": sorted(policy_raw),
                                 "pricing": sorted(pricing_raw)})
