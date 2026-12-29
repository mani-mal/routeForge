import logging
import re
import math
import sys

from app.config.loader import load_settings
from app.config.schema import (
    DETECTOR_MAX_QUEUED_RANGE, QUALITY_FLOOR_MODES, BreakerCfg, PolicyCfg, PricingCfg, RoutingCfg, ServingCfg, Settings,
)
from app.policy.enums import (
    ONPREM_PROVIDER, POLICY_MODES, RISK_CLASS, SENSITIVITY, TIERS,
)
from app.policy.merge import PROTECTED_ENTITIES
from app.policy.enums import PROMPT_RETENTION_VALUES, RAW_SENSITIVE_VALUES
from app.policy.enums import RESIDENCY as valid_residency
from app.prompts.store import load_artifact
from app.routing import switchyard as _switchyard
from app.routing.strategy import _STRATEGIES as _KNOWN_STRATEGIES


def _data_handling_token(v) -> str | None:
    """Normalize one declared prompt_retention/accepts_raw_sensitive value
    the same way the read-time resolvers do (lowercase, stripped). `None`
    means "not declared here" and is never linted -- an undeclared value is
    the normal, expected state (design §2)."""
    if v is None:
        return None
    return str(v).strip().lower()


log = logging.getLogger(__name__)

# RFC 7230 tchar+
_HTTP_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
# Hop-by-hop / credential headers a session key must never overwrite.
_RESERVED_SESSION_HEADERS = frozenset({
    "authorization", "proxy-authorization", "host", "content-length",
    "content-type", "transfer-encoding", "connection", "cookie", "api-key",
    "x-api-key"})

def _content_guard_breaker_errors(v: object, timeout_ms: object = None) -> list[str]:
    """B132: serving.yaml policy.content_guard_breaker. Bounded so a typo can
    neither trip every guard endpoint on one failure nor hold one open for
    days. A malformed block reaches here raw (schema.breaker_cfg_or_raw)."""
    where = "CONTENT_GUARD_LIMIT_OUT_OF_RANGE serving.yaml policy.content_guard_breaker"
    if not isinstance(v, BreakerCfg):
        if not isinstance(v, dict):
            return [f"{where} must be a mapping of enabled, failure_threshold, "
                    f"cooldown_s, max_cooldown_s; got {v!r}"]
        unknown = sorted(set(v) - set(BreakerCfg.model_fields))
        if unknown:
            return [f"{where} has unknown key(s) {unknown}; allowed: "
                    f"{sorted(BreakerCfg.model_fields)}"]
        if "enabled" in v and not isinstance(v["enabled"], bool):
            return [f"{where}.enabled must be true or false; got {v['enabled']!r}"]
        ft = v.get("failure_threshold")
        if "failure_threshold" in v and (not isinstance(ft, int) or isinstance(ft, bool)):
            return [f"{where}.failure_threshold must be an integer from 1 to 100; "
                    f"got {ft!r}"]
        for k in ("cooldown_s", "max_cooldown_s"):
            if k in v and (isinstance(v[k], bool) or not isinstance(v[k], (int, float))):
                return [f"{where}.{k} must be a number of seconds; got {v[k]!r}"]
        return [f"{where} is invalid; got {v!r}"]  # unreachable by construction
    errs: list[str] = []
    if not 1 <= v.failure_threshold <= 100:
        errs.append(f"{where}.failure_threshold must be an integer from 1 to 100; "
                    f"got {v.failure_threshold!r}")
    if not 1 <= v.cooldown_s <= 3600:
        errs.append(f"{where}.cooldown_s must be from 1 to 3600 seconds; "
                    f"got {v.cooldown_s!r}")
    if not v.cooldown_s <= v.max_cooldown_s <= 86400:
        errs.append(f"{where}.max_cooldown_s must be from cooldown_s "
                    f"({v.cooldown_s!r}) to 86400 seconds; got {v.max_cooldown_s!r}")
    # A guard evaluation started while closed can outlive a shorter cooldown
    # (layer backstop = 2 x timeout) and be taken as the half-open trial,
    # ratcheting the cooldown.
    if (isinstance(timeout_ms, int) and not isinstance(timeout_ms, bool)
            and timeout_ms > 0 and isinstance(v.cooldown_s, (int, float))
            and not isinstance(v.cooldown_s, bool)
            and 1 <= v.cooldown_s <= 3600 and v.cooldown_s < 2 * timeout_ms / 1000):
        errs.append(f"{where}.cooldown_s must be at least 2 x content_guard_timeout_ms "
                    f"({2 * timeout_ms / 1000:g} s, the layer backstop); got "
                    f"cooldown_s={v.cooldown_s!r} with content_guard_timeout_ms={timeout_ms!r}")
    return errs


def _content_guard_v2_errors(serving) -> list[str]:
    """B131: serving.yaml policy.content_guard_required / _presets /
    _default_preset. Presets go through the app guard's own parser and ReDoS
    screen, so one validator decides both; messages carry the parser's reason
    code and the preset NAME only, never a rule value."""
    from app.policy.guard.config import (CONTENT_GUARD_MODES_ALL, MODE_RANK,
                                         GuardConfigError, _SLUG, parse_guard_config,
                                         screen_guard_regexes)
    errs: list[str] = []
    ceiling = serving.content_guard_required
    if not isinstance(ceiling, str) or ceiling not in CONTENT_GUARD_MODES_ALL:
        hint = (" (YAML reads a bare off/on as a boolean: quote it, e.g. \"off\")"
                if isinstance(ceiling, bool) else "")
        errs.append("CONTENT_GUARD_REQUIRED_INVALID serving.yaml "
                    "policy.content_guard_required must be one of "
                    f"{list(CONTENT_GUARD_MODES_ALL)}; got {ceiling!r}{hint}")
    presets = serving.content_guard_presets
    names: set[str] = set()
    parsed: dict = {}
    if not isinstance(presets, dict):
        errs.append("CONTENT_GUARD_PRESET_INVALID serving.yaml "
                    "policy.content_guard_presets must be a mapping of preset name "
                    f"to guard config; got {type(presets).__name__}")
    else:
        for name, body in presets.items():
            if not isinstance(name, str) or not _SLUG.fullmatch(name):
                errs.append("CONTENT_GUARD_PRESET_INVALID serving.yaml "
                            f"policy.content_guard_presets: bad preset name {name!r} "
                            "(lowercase letters, digits, _ and -; at most 64)")
                continue
            try:
                if not isinstance(body, dict):
                    raise GuardConfigError("bad_shape")
                cfg = parse_guard_config(body)
                if cfg.reserved_dropped:
                    # Tolerated on a stored app row (upgrade); never in YAML.
                    raise GuardConfigError("reserved_category")
                screen_guard_regexes(cfg)
            except GuardConfigError as exc:
                errs.append(f"CONTENT_GUARD_PRESET_INVALID serving.yaml "
                            f"policy.content_guard_presets.{name}: {exc.reason}")
                continue
            names.add(name)
            parsed[name] = cfg
    default = serving.content_guard_default_preset
    if default is not None and default not in names:
        errs.append("CONTENT_GUARD_DEFAULT_PRESET_UNKNOWN serving.yaml "
                    f"policy.content_guard_default_preset={default!r} names no valid "
                    f"preset; defined: {sorted(names)}")
    if (isinstance(ceiling, str) and ceiling in ("monitor", "enforce")
            and default is None):
        errs.append("CONTENT_GUARD_CEILING_NEEDS_DEFAULT_PRESET serving.yaml "
                    f"policy.content_guard_required={ceiling!r} needs "
                    "policy.content_guard_default_preset: apps with no guard config "
                    "run that preset (without one, every such app would be refused)")
    if (isinstance(ceiling, str) and ceiling in ("monitor", "enforce")
            and default in parsed):
        # The default preset is what an unguarded app runs under the ceiling,
        # so it must itself satisfy the ceiling (final review M3).
        dcfg = parsed[default]
        if not dcfg.has_layers:
            errs.append("CONTENT_GUARD_DEFAULT_PRESET_NO_LAYERS serving.yaml "
                        f"policy.content_guard_default_preset={default!r} has no layer "
                        "to run; under a ceiling every unguarded app would be refused")
        if MODE_RANK[dcfg.mode] < MODE_RANK[ceiling]:
            errs.append("CONTENT_GUARD_DEFAULT_PRESET_BELOW_CEILING serving.yaml "
                        f"policy.content_guard_default_preset={default!r} has mode "
                        f"{dcfg.mode!r}, below policy.content_guard_required={ceiling!r}")
    return errs


# One owner per concern (CLAUDE.md "Configuration"): the top-level keys each
# file owns, computed from the schema models so the table cannot drift from
# them. serving.yaml's `policy` and `server` sections are flattened by the
# loader into ServingCfg fields: the sections are owned top-level keys, but the
# flattened field names are not (the loader never reads them at the top level,
# so one written there is ignored and must warn, not pass silently).
_SERVING_FLATTENED = frozenset({
    "pii_detection", "allow_app_pii_downgrade", "allow_app_passthrough",
    "default_policy_mode", "reject_stream_requests", "stream_keepalive_s",
    "derive_session_id", "tool_args_min_score", "tool_args_bar_types",
    "max_risk_min_score",
    "auth_cache_ttl_s",
    "content_guard_timeout_ms", "content_guard_max_scan_chars", "content_guard_max_chunks",
    "content_guard_breaker",
    "content_guard_required", "content_guard_presets", "content_guard_default_preset",
    # Not read from serving.yaml at all: SP_SNAPSHOT_FLUSH_S (env) only.
    "snapshot_flush_s",
})
def _model_liveness_errors(ml) -> list[str]:
    """B156: serving.yaml `model_liveness`. A wrong type or a value out of
    range would either hammer endpoints or check nothing, silently, so each
    is a named boot failure (MODEL_LIVENESS_INVALID)."""
    errs: list[str] = []
    pre = "MODEL_LIVENESS_INVALID serving.yaml model_liveness"
    if not isinstance(ml.enabled, bool):
        errs.append(f"{pre}.enabled must be true or false; got {ml.enabled!r}")

    def _num(v) -> float | None:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        return float(v)
    iv = _num(ml.interval_s)
    if iv is None or not 10 <= iv <= 86400:
        errs.append(f"{pre}.interval_s must be a number from 10 to 86400; "
                    f"got {ml.interval_s!r}")
    to = _num(ml.timeout_s)
    if to is None or not 0 < to <= 60:
        errs.append(f"{pre}.timeout_s must be a number above 0 and at most 60; "
                    f"got {ml.timeout_s!r}")
    elif iv is not None and to >= iv:
        errs.append(f"{pre}.timeout_s ({ml.timeout_s!r}) must be below "
                    f"interval_s ({ml.interval_s!r})")
    mc = ml.max_concurrency
    if isinstance(mc, bool) or not isinstance(mc, int) or not 1 <= mc <= 64:
        errs.append(f"{pre}.max_concurrency must be an integer from 1 to 64; "
                    f"got {mc!r}")
    for key in sorted(ml.model_extra or {}):
        errs.append(f"{pre}.{key} is not a known key (known: "
                    f"{', '.join(sorted(type(ml).model_fields))})")
    return errs


OWNED_KEYS: dict[str, frozenset[str]] = {
    "serving": (frozenset(ServingCfg.model_fields) - _SERVING_FLATTENED) | {"policy", "server"},
    "policy": frozenset(PolicyCfg.model_fields),
    "routing": frozenset(RoutingCfg.model_fields),
    "pricing": frozenset(PricingCfg.model_fields),
}


class ConfigLintError(Exception):
    """Raised when a startup config invariant is violated."""


_ENV_VAR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _langfuse_provisioning_errors(lf) -> list[str]:
    """B15(c): the per-app project provisioning switches. The org key is named
    by env var, never inlined, so a value that looks like a key (or is not an
    env-var name at all) is refused -- and not echoed back into the log."""
    errs: list[str] = []
    if lf.provision_on_create and not lf.provision_projects:
        errs.append("LANGFUSE_PROVISION_ON_CREATE_WITHOUT_PROVISION "
                    "observability.langfuse.provision_on_create needs "
                    "provision_projects: true")
    if lf.provision_projects and not lf.enabled:
        errs.append("LANGFUSE_PROVISION_WITHOUT_LANGFUSE "
                    "observability.langfuse.provision_projects needs "
                    "observability.langfuse.enabled: true")
    for field in ("org_public_key_env", "org_secret_key_env"):
        value = getattr(lf, field)
        if not _ENV_VAR_NAME.match(value or ""):
            errs.append(f"LANGFUSE_ORG_KEY_ENV_INVALID observability.langfuse.{field} "
                        "must be the NAME of an environment variable (letters, digits, "
                        "underscore), not the key itself")
        elif value.lower().startswith(("pk_lf", "sk_lf")):
            errs.append(f"LANGFUSE_ORG_KEY_ENV_INVALID observability.langfuse.{field} "
                        "looks like a key; it must name the env var that holds it")
    return errs


def lint_settings(s: Settings) -> list[str]:
    errs: list[str] = []

    serv_prov = set(s.serving.providers)
    pool_prov = {c.provider for c in s.routing.model_pool}
    price_prov = {p.provider for p in s.pricing.models.values()}
    # Subset, not equality: every provider USED by the pool/pricing must be
    # DECLARED in serving, but serving may declare a provider with no YAML pool
    # member (e.g. onprem) — its members come from onboarding at runtime, not
    # the static config.
    if not (pool_prov <= serv_prov and price_prov <= serv_prov):
        errs.append(f"PROVIDER_UNDECLARED pool={sorted(pool_prov)} "
                    f"pricing={sorted(price_prov)} not subset of serving={sorted(serv_prov)}")

    if ONPREM_PROVIDER not in serv_prov:
        errs.append(f"ONPREM_PROVIDER_MISSING {ONPREM_PROVIDER!r} must be declared "
                    f"under serving.providers (enabled may be false); "
                    f"declared={sorted(serv_prov)}")

    tiers = set(s.routing.tiers)
    if tiers != set(TIERS):
        errs.append(f"TIER_SET_NONCANONICAL routing.tiers={sorted(tiers)}; "
                    f"extra={sorted(tiers - set(TIERS))} "
                    f"missing={sorted(set(TIERS) - tiers)}")
    for k in sorted(set(s.routing.risk_floors) - RISK_CLASS):
        errs.append(f"RISK_FLOOR_CLASS_UNKNOWN {k} not in {sorted(RISK_CLASS)}")
    for k in sorted(RISK_CLASS - set(s.routing.risk_floors)):
        errs.append(f"RISK_FLOOR_CLASS_MISSING {k} has no routing.risk_floors entry")
    pool_tiers = [c.tier for c in s.routing.model_pool]
    for t in s.routing.risk_floors.values():
        if t not in tiers:
            errs.append(f"RISK_FLOOR_TIER_UNKNOWN {t} not in {sorted(tiers)}")
    for t in set(pool_tiers):
        if t not in tiers:
            errs.append(f"POOL_TIER_UNKNOWN {t} not in {sorted(tiers)}")
    # An empty YAML tier is legal now (no TIER_HAS_NO_MEMBER check) — on-prem
    # tiers are populated by onboarding at runtime, not the static pool.
    for name, p in s.pricing.models.items():
        if p.tier not in tiers:
            errs.append(f"PRICING_TIER_UNKNOWN {name}:{p.tier}")

    # Pool-slug <-> pricing-slug cross-check: every cloud built-in in the pool
    # must have a matching pricing row, or LiteLLMBackend.generate's
    # `price.models[cand.name]` lookup KeyErrors at request time instead of at
    # boot. (Onboarded on-prem rows carry their own price via the registry, so
    # they are exempt — this only covers static YAML pool members.)
    price_names = set(s.pricing.models)
    for c in s.routing.model_pool:
        if c.name not in price_names:
            errs.append(f"POOL_MODEL_NO_PRICE {c.name}")

    for t in tiers:
        if t not in s.routing.tier_quality:
            errs.append(f"TIER_QUALITY_MISSING {t}")
    for t, q in s.routing.tier_quality.items():
        if not (0.0 <= q <= 1.0):
            errs.append(f"TIER_QUALITY_OUT_OF_RANGE {t}={q}")
    for c in s.routing.model_pool:
        if c.quality is not None and not (0.0 <= c.quality <= 1.0):
            errs.append(f"POOL_QUALITY_OUT_OF_RANGE {c.name}={c.quality}")
    # B81: a declared reasoning-effort list is ENFORCED (feasible-set stage
    # 6b), so a typo'd level ("High") would silently exclude the model from
    # every request naming the real one. Non-empty, known levels only --
    # the same rule the admin API applies to an onboarded row.
    from app.models import REASONING_EFFORTS
    for c in s.routing.model_pool:
        if c.reasoning_efforts is None:
            continue
        bad = [e for e in c.reasoning_efforts if e not in REASONING_EFFORTS]
        if bad or not c.reasoning_efforts:
            errs.append(f"REASONING_EFFORT_UNKNOWN model_pool:{c.name} "
                        f"{bad or '(empty list)'} not in {list(REASONING_EFFORTS)}")

    # P2a measured routing signals (routing.yaml `signals`). Every canonical
    # tier needs an unmeasured-fallback latency, and it must be positive --
    # a zero/negative value would make the normalized latency term degenerate
    # rather than reproduce the pre-P2a identity property (spec §6.2).
    for t in tiers:
        if t not in s.routing.signals.tier_latency_ms:
            errs.append(f"TIER_LATENCY_MISSING {t}")
    for t, ms in s.routing.signals.tier_latency_ms.items():
        if ms <= 0:
            errs.append(f"TIER_LATENCY_NOT_POSITIVE {t}={ms}")
    # `latency_scale_ms` is the divisor in `DefaultRoutingStrategy.rank`'s
    # `lat.value / signals_cfg.latency_scale_ms` normalization -- a zero (or
    # negative) value passes every other check above and then raises
    # ZeroDivisionError on the first scored request (app/routing/strategy.py).
    if s.routing.signals.latency_scale_ms <= 0:
        errs.append("LATENCY_SCALE_NOT_POSITIVE "
                    f"{s.routing.signals.latency_scale_ms}")
    # Observation-log writer knobs (signal hardening, spec §3.3/§7).
    # All three must be positive (zero or negative breaks the writer).
    sig = s.routing.signals
    if sig.flush_interval_s <= 0:
        errs.append(f"SIGNALS_FLUSH_INTERVAL_NOT_POSITIVE {sig.flush_interval_s}")
    if sig.max_buffer < 1:
        errs.append(f"SIGNALS_MAX_BUFFER_NOT_POSITIVE {sig.max_buffer}")
    if sig.max_seed_obs_per_model < 1:
        errs.append(f"SIGNALS_MAX_SEED_OBS_NOT_POSITIVE {sig.max_seed_obs_per_model}")

    # B86: the auth-cache TTL may be 0 (disabled) but must be a finite,
    # non-negative number (inf would never expire; NaN would silently disable).
    ttl = s.serving.auth_cache_ttl_s
    if not math.isfinite(ttl):
        errs.append(f"AUTH_CACHE_TTL_NOT_FINITE {ttl}")
    elif ttl < 0:
        errs.append(f"AUTH_CACHE_TTL_NEGATIVE {ttl}")
    # B86: the snapshot flush interval (SP_SNAPSHOT_FLUSH_S) must be a finite
    # positive number: zero or negative would busy-spin the flush loop.
    flush_s = s.serving.snapshot_flush_s
    if not math.isfinite(flush_s):
        errs.append(f"SNAPSHOT_FLUSH_INTERVAL_INVALID {flush_s}")
    elif flush_s <= 0:
        errs.append(f"SNAPSHOT_FLUSH_INTERVAL_NOT_POSITIVE {flush_s}")

    # Step-7 circuit breaker (routing.yaml `breaker`). Zero/negative values
    # would open a circuit on no failures or never let it recover.
    brk = s.routing.breaker
    if brk.failure_threshold < 1:
        errs.append(f"BREAKER_THRESHOLD_NOT_POSITIVE {brk.failure_threshold}")
    if brk.cooldown_s <= 0:
        errs.append(f"BREAKER_COOLDOWN_NOT_POSITIVE {brk.cooldown_s}")
    if brk.max_cooldown_s < brk.cooldown_s:
        errs.append(f"BREAKER_MAX_COOLDOWN_BELOW_COOLDOWN "
                    f"{brk.max_cooldown_s} < {brk.cooldown_s}")

    # P2b-3 offline quality calibration: the background refresh loop divides
    # (conceptually, sleeps on) this interval -- a non-positive value would
    # busy-loop or never refresh. Single-owned in routing.yaml.
    if s.routing.quality_refresh_s <= 0:
        errs.append(f"QUALITY_REFRESH_NOT_POSITIVE {s.routing.quality_refresh_s}")

    # B80 quality floors: closed mode set, floors finite in (0, 1], workload
    # keys must already match the outcomes workload grammar (never normalised).
    qf = s.routing.quality_floors
    if qf.mode not in QUALITY_FLOOR_MODES:
        errs.append(f"QUALITY_FLOOR_MODE_UNKNOWN {qf.mode} "
                    f"(allowed: {', '.join(QUALITY_FLOOR_MODES)})")
    from app.apps.outcomes import _WORKLOAD_RE  # lazy: avoid import cycle
    for wl, floor in qf.workloads.items():
        if not _WORKLOAD_RE.fullmatch(wl):
            errs.append(f"QUALITY_FLOOR_WORKLOAD_INVALID {wl}")
        if not (math.isfinite(floor) and 0.0 < floor <= 1.0):
            errs.append(f"QUALITY_FLOOR_OUT_OF_RANGE {wl} {floor}")

    # B81 step 2a reasoning_effort_routing: closed mode set, SDK levels, a
    # non-inverted range, every table level and `default` inside it, workload
    # keys in the outcomes grammar. Checked whatever the mode, as B80 does.
    from app.routing.effort import effort_config_errors  # lazy: avoid import cycle
    errs.extend(effort_config_errors(s.routing.reasoning_effort_routing))

    # `availability` is the renamed scoring weight (was `capacity`); a
    # routing.yaml with neither key is a boot failure, not a silent 0 weight.
    if "availability" not in s.routing.weights:
        errs.append("WEIGHT_MISSING availability (routing.yaml; "
                    "`capacity` is the deprecated alias)")

    # The router prices every request's output at this when the client sends
    # no max_tokens; a policy.yaml without it would KeyError (500) per request.
    if "default_estimated_output_tokens" not in s.policy.budgets:
        errs.append("BUDGET_KEY_MISSING budgets.default_estimated_output_tokens "
                    "(policy.yaml)")

    scale = set(s.policy.sensitivity_scale)
    if scale != SENSITIVITY:
        errs.append(f"SENSITIVITY_ENUM_NONCANONICAL policy.sensitivity_scale="
                    f"{sorted(scale)}; extra={sorted(scale - SENSITIVITY)} "
                    f"missing={sorted(SENSITIVITY - scale)}")
    if s.policy.default_sensitivity not in scale:
        errs.append(f"DEFAULT_SENSITIVITY_UNKNOWN {s.policy.default_sensitivity}")
    for r in s.policy.sensitivity_rules:
        if r.sensitivity not in scale:
            errs.append(f"RULE_SENSITIVITY_UNKNOWN {r.sensitivity}")

    for r in s.policy.sensitivity_rules:
        if r.risk_class not in RISK_CLASS:
            errs.append(f"RULE_RISK_CLASS_UNKNOWN {r.risk_class} not in "
                        f"{sorted(RISK_CLASS)}")

    # B100: Switchyard is checked only when switched on, so a deployment
    # without the optional extra boots unchanged. (The adapter package reads
    # package metadata; it never imports `switchyard`.)
    sw = s.routing.switchyard
    if sw.mode != "off":
        version = _switchyard.installed_version()
        if version is None:
            errs.append(f"SWITCHYARD_NOT_INSTALLED routing.switchyard.mode="
                        f"{sw.mode!r} but nemo-switchyard is not installed "
                        f"(install the `switchyard` extra: uv sync --extra switchyard)")
        elif not _switchyard.is_supported(version):
            errs.append(f"SWITCHYARD_VERSION_UNSUPPORTED nemo-switchyard "
                        f"{version} is installed; supported: "
                        f"{_switchyard.SUPPORTED}")
        if sw.algorithm != "stage_router" or sw.classifier is not None:
            errs.append(f"SWITCHYARD_ALGORITHM_UNKNOWN routing.switchyard."
                        f"algorithm={sw.algorithm!r} classifier="
                        f"{'set' if sw.classifier is not None else 'unset'}; "
                        f"only `stage_router` without a `classifier` is "
                        f"allowed until B111")

    # One owner per concern. A top-level key another file owns is a boot
    # failure; one nobody owns only warns (a stale key, e.g. a removed switch,
    # must not take down a customer's boot).
    for fname, keys in s.config_keys.items():
        for k in keys:
            if k in OWNED_KEYS[fname]:
                continue
            owners = sorted(f for f, ks in OWNED_KEYS.items() if k in ks)
            if owners:
                errs.append(f"CONCERN_IN_WRONG_FILE {k!r} is in {fname}.yaml but is "
                            f"owned by {owners[0]}.yaml")
            else:
                log.warning("UNKNOWN_CONFIG_KEY %r in %s.yaml is owned by no file "
                            "and is ignored", k, fname)

    residency_values = [("rule", r.residency) for r in s.policy.sensitivity_rules]
    residency_values += [(f"tenant:{name}", t.default_residency)
                         for name, t in s.policy.tenants.items()]
    for where, val in residency_values:
        if val not in valid_residency:
            errs.append(
                f"RESIDENCY_UNKNOWN {where}={val} not in {sorted(valid_residency)}")

    # Every ENABLED provider must have a LiteLLM route, or the backend can't
    # reach it. Disabled providers are skipped (their models are filtered out
    # of any request's candidate pool upstream). onprem availability is now
    # per-model (onboarded rows, probed at onboard time), not a boot-time
    # backend axis, so this is just providers.*.enabled.
    for pname, pcfg in s.serving.providers.items():
        enabled = pcfg.enabled
        if enabled and not pcfg.litellm_prefix:
            errs.append(f"PROVIDER_NO_LITELLM_MAP {pname} has no litellm_prefix")

    # Feature 3 (DSPy prompt-optimization) Task 1: every routing.prompt_opt
    # pin must resolve to a real, well-formed artifact on disk. Re-resolves
    # independently from disk (not from `s.active_prompts`) so this check is
    # authoritative even when the loader deferred (see
    # app/config/loader.py::load_settings) because SOME other pin failed --
    # fail closed, never a silent skip (CLAUDE.md rule 5).
    for prompt_id, label in s.routing.prompt_opt.active.items():
        try:
            artifact = load_artifact(s.routing.prompt_opt.artifacts_dir, prompt_id, label)
        except ValueError as e:
            errs.append(f"PROMPT_ARTIFACT_INVALID {prompt_id}:{label} {e}")
            continue
        if artifact is None:
            errs.append(f"PROMPT_ACTIVE_MISSING {prompt_id}:{label}")

    # P1b endpoint data-handling declarations (design §7). `region` is
    # customer vocabulary with NO enum -- deliberately never linted here (an
    # unrecognised token is a legal declaration, not a drift).
    # `prompt_retention`/`accepts_raw_sensitive` DO have a fixed enum, and a
    # malformed declaration on either source is a boot failure, matching the
    # existing drift-becomes-boot-failure posture (POOL_TIER_UNKNOWN /
    # PRICING_TIER_UNKNOWN). Unset (None) is "not declared here" and is
    # never an error -- only a value that IS present and doesn't match.
    for pname, pcfg in s.serving.providers.items():
        retention = _data_handling_token(pcfg.prompt_retention)
        if retention is not None and retention not in PROMPT_RETENTION_VALUES:
            errs.append(
                f"PROVIDER_PROMPT_RETENTION_UNKNOWN providers.{pname} "
                f"prompt_retention={pcfg.prompt_retention!r} not in "
                f"{sorted(PROMPT_RETENTION_VALUES)}")
        raw = _data_handling_token(pcfg.accepts_raw_sensitive)
        if raw is not None and raw not in RAW_SENSITIVE_VALUES:
            errs.append(
                f"PROVIDER_RAW_SENSITIVE_UNKNOWN providers.{pname} "
                f"accepts_raw_sensitive={pcfg.accepts_raw_sensitive!r} not in "
                f"{sorted(RAW_SENSITIVE_VALUES)}")
    # B140: each forwarded session header name must be a valid HTTP token
    # (RFC 7230 tchar), or the on-prem call would fail at the wire.
    for pname, pcfg in s.serving.providers.items():
        seen: set[str] = set()
        for hname in pcfg.session_headers:
            if not _HTTP_TOKEN.fullmatch(hname or ""):
                errs.append(f"SESSION_HEADER_INVALID providers.{pname} "
                            f"session_headers entry {hname!r} is not a valid "
                            f"HTTP header name (RFC 7230 token)")
                continue
            low = hname.lower()
            if low in _RESERVED_SESSION_HEADERS:
                errs.append(f"SESSION_HEADER_RESERVED providers.{pname} "
                            f"session_headers entry {hname!r} is a reserved "
                            f"hop/auth header and may not carry a session key")
            if low in seen:
                errs.append(f"SESSION_HEADER_DUPLICATE providers.{pname} "
                            f"session_headers entry {hname!r} repeats a name "
                            f"(header names are case-insensitive)")
            seen.add(low)
    # P2b-2 routing outcome records (serving.yaml `outcomes`). retention_days
    # <= 0 would make prune_outcomes's cutoff useless (deletes everything, or
    # nothing ever ages out depending on sign) -- a named boot failure, not a
    # silent no-op retention policy.
    if s.serving.outcomes.retention_days <= 0:
        errs.append(
            f"OUTCOMES_RETENTION_NOT_POSITIVE {s.serving.outcomes.retention_days}")

    for c in s.routing.model_pool:
        retention = _data_handling_token(c.prompt_retention)
        if retention is not None and retention not in PROMPT_RETENTION_VALUES:
            errs.append(
                f"POOL_PROMPT_RETENTION_UNKNOWN model_pool:{c.name} "
                f"prompt_retention={c.prompt_retention!r} not in "
                f"{sorted(PROMPT_RETENTION_VALUES)}")
        raw = _data_handling_token(c.accepts_raw_sensitive)
        if raw is not None and raw not in RAW_SENSITIVE_VALUES:
            errs.append(
                f"POOL_RAW_SENSITIVE_UNKNOWN model_pool:{c.name} "
                f"accepts_raw_sensitive={c.accepts_raw_sensitive!r} not in "
                f"{sorted(RAW_SENSITIVE_VALUES)}")

    # B69: the deployment's tool-argument bar is a score; outside [0, 1] it
    # either rewrites nothing or everything, silently. Named boot failure.
    bar = s.serving.tool_args_min_score
    if isinstance(bar, bool) or not isinstance(bar, (int, float)) or not 0.0 <= bar <= 1.0:
        errs.append(
            f"TOOL_ARGS_MIN_SCORE_OUT_OF_RANGE serving.yaml policy.tool_args_min_score "
            f"must be a number from 0.0 to 1.0; got {bar!r}")
    # B122: the per-app risk_min_score ceiling is a score too. Outside [0, 1]
    # compile_policy denies it to 0.0 (axis off); the lint makes that loud.
    ceiling = s.serving.max_risk_min_score
    if (isinstance(ceiling, bool) or not isinstance(ceiling, (int, float))
            or not 0.0 <= ceiling <= 1.0):
        errs.append(
            f"MAX_RISK_MIN_SCORE_OUT_OF_RANGE serving.yaml policy.max_risk_min_score "
            f"must be a number from 0.0 to 1.0; got {ceiling!r}")
    # Content guard deployment limits: bounded so a typo can neither disable
    # the timeout nor make a scan unbounded.
    for name, lo, hi in (("content_guard_timeout_ms", 100, 30000),
                            ("content_guard_max_scan_chars", 1000, 200000),
                            ("content_guard_max_chunks", 1, 64)):
        v = getattr(s.serving, name)
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            errs.append(
                f"CONTENT_GUARD_LIMIT_OUT_OF_RANGE serving.yaml policy.{name} "
                f"must be an integer from {lo} to {hi}; got {v!r}")
    errs.extend(_content_guard_breaker_errors(
        s.serving.content_guard_breaker, s.serving.content_guard_timeout_ms))
    # B119: the detector executor's admission bound is always on -- a value
    # that is not an integer in range would either refuse every request or
    # bound nothing, silently. Named boot failure.
    lo, hi = DETECTOR_MAX_QUEUED_RANGE
    de = s.serving.detector_executor
    mq = de.max_queued
    if isinstance(mq, bool) or not isinstance(mq, int) or not lo <= mq <= hi:
        errs.append(
            f"DETECTOR_EXECUTOR_INVALID serving.yaml detector_executor.max_queued "
            f"must be an integer from {lo} to {hi}; got {mq!r}")
    for key in sorted(de.model_extra or {}):
        errs.append(
            f"DETECTOR_EXECUTOR_INVALID serving.yaml detector_executor.{key} is not a "
            f"known key (known: {', '.join(sorted(type(de).model_fields))})")
    if not isinstance(de.stream_lane, bool):
        errs.append(
            "DETECTOR_EXECUTOR_INVALID serving.yaml detector_executor.stream_lane "
            f"must be true or false; got {de.stream_lane!r}")
    errs.extend(_model_liveness_errors(s.serving.model_liveness))
    errs.extend(_content_guard_v2_errors(s.serving))
    # B69: the types the bar applies to. Each a non-empty string; never a
    # PROTECTED type -- the list can never put US_SSN under the bar (the bar
    # never exempts it anyway; this makes the misconfiguration loud).
    bar_types = s.serving.tool_args_bar_types
    if not isinstance(bar_types, list) or not all(
            isinstance(t, str) and t.strip() for t in bar_types):
        errs.append(
            "TOOL_ARGS_BAR_TYPES_INVALID serving.yaml policy.tool_args_bar_types must "
            f"be a list of non-empty entity-type strings; got {bar_types!r}")
    else:
        protected = sorted(set(bar_types) & PROTECTED_ENTITIES)
        if protected:
            errs.append(
                f"TOOL_ARGS_BAR_TYPE_PROTECTED serving.yaml policy.tool_args_bar_types "
                f"names {protected}, which carry an absolute redaction guarantee "
                "(CLAUDE.md rules 3/8) and can never be subject to the bar")

    errs.extend(_langfuse_provisioning_errors(s.serving.observability.langfuse))
    return errs


def enforce(s: Settings) -> None:
    # routing.strategy names a real RoutingStrategy (app/routing/strategy.py's
    # registry) or boot fails loud -- an unknown name must never silently fall
    # back to "default" (CLAUDE.md rule 5, fail closed).
    if s.routing.strategy not in _KNOWN_STRATEGIES:
        raise ConfigLintError(
            f"routing.strategy={s.routing.strategy!r} is not a known strategy; "
            f"known strategies: {sorted(_KNOWN_STRATEGIES)}")

    lf = s.serving.observability.langfuse
    if lf.enabled and not lf.redact_on_export:
        raise ConfigLintError(
            "observability.langfuse.redact_on_export must be true when langfuse is "
            "enabled (egress redaction is mandatory; see CLAUDE.md rule 2)")

    # Eval-capture mode. Enum first (a typo must fail closed with a named
    # violation, not silently behave as `off`).
    _valid_capture = ("off", "redacted", "full")
    if lf.capture_io not in _valid_capture:
        raise ConfigLintError(
            f"observability.langfuse.capture_io must be one of {_valid_capture}; "
            f"got {lf.capture_io!r}")
    # `full` writes RAW prompts/completions into telemetry — a second copy of
    # sensitive data (CLAUDE.md rule 2/6). Residency beats eval convenience: if
    # ANY tenant is onprem_only, that tenant's raw PHI would land in the (single,
    # shared) Langfuse project, leaving the boundary. Reject at boot rather than
    # leak silently. `redacted` is the eval-safe mode for a shared project.
    if lf.enabled and lf.capture_io == "full":
        onprem_tenants = sorted(
            name for name, t in s.policy.tenants.items()
            if t.default_residency == "onprem_only")
        if onprem_tenants:
            raise ConfigLintError(
                "observability.langfuse.capture_io='full' captures RAW request I/O "
                "into telemetry, but these tenants are onprem_only and would leave "
                f"the residency boundary: {onprem_tenants}. Use 'redacted', or point "
                "at a residency-local Langfuse with no onprem_only tenant "
                "(CLAUDE.md rule 6 — residency beats the eval-capture convenience).")
        # No onprem tenant, but raw capture is still on — make it loud.
        import logging
        logging.getLogger("serving.obs").warning(
            "observability.langfuse.capture_io='full': RAW request/response I/O is "
            "being written to Langfuse for eval. Ensure the target project is "
            "residency-local and access-controlled with a retention TTL.")

    # Deployment-wide protection posture. Enum first, same rationale as
    # capture_io above: a typo (`passthru`) currently loads fine and resolves to
    # "not passthrough" — safe in direction, but SILENT, and a silent
    # misconfiguration of the axis that decides whether the gate runs at all is
    # exactly what the boot lint exists to turn into a named boot failure
    # (CLAUDE.md "Config lint at startup"; rule 5 — fail closed, loudly).
    if s.serving.default_policy_mode not in POLICY_MODES:
        raise ConfigLintError(
            f"POLICY_MODE_UNKNOWN policy.default_policy_mode must be one of "
            f"{list(POLICY_MODES)}; got {s.serving.default_policy_mode!r}")

    ccr = s.serving.context_optimization.ccr
    if ccr.enabled and ccr.residency != "local_only":
        raise ConfigLintError(
            "context_optimization.ccr.residency must be 'local_only' "
            f"(CCR is a local cache of originals; got {ccr.residency!r})")
    if ccr.enabled and ccr.export_to_telemetry is not False:
        raise ConfigLintError(
            "context_optimization.ccr.export_to_telemetry must be false "
            "(CCR contents are originals and must never reach telemetry)")

    # Feature 3 (DSPy prompt-optimization) Task 1: fail-closed human-gate
    # guard. A managed prompt may only go live once an operator has marked it
    # `verified: true` AND pinned it active (CLAUDE.md rule 4 -- human-gated
    # promotion; rule 5 -- fail closed). Reuse `s.active_prompts` when the
    # loader already resolved it (the all-success case); otherwise load the
    # pin fresh -- a resolution failure here is skipped, not raised, because
    # `lint_settings` above/below already reports it by name
    # (PROMPT_ACTIVE_MISSING/PROMPT_ARTIFACT_INVALID) and this guard's job is
    # only to judge `verified`, not existence/validity.
    for prompt_id, label in s.routing.prompt_opt.active.items():
        artifact = s.active_prompts.get(prompt_id)
        if artifact is None:
            try:
                artifact = load_artifact(s.routing.prompt_opt.artifacts_dir, prompt_id, label)
            except ValueError:
                continue  # reported as PROMPT_ARTIFACT_INVALID by lint_settings
            if artifact is None:
                continue  # reported as PROMPT_ACTIVE_MISSING by lint_settings
        if not artifact.verified:
            raise ConfigLintError(
                f"routing.prompt_opt pins an UNVERIFIED prompt {prompt_id}:{label}; "
                "a managed prompt must be human-verified (verified: true) before "
                "activation (CLAUDE.md rule 5 — fail closed; rule 4 — human-gated "
                "promotion)")
    # Persistent memory (Feature 5) — same CCR-class posture, plus an
    # enforced-TTL guard the CCR block doesn't need (CCR always sets a
    # ttl_hours > 0 by convention; memory adds an explicit boot-fail so an
    # unbounded memory cache can never ship). CLAUDE.md rule 6.
    mem = s.serving.memory
    if mem.enabled and mem.residency != "local_only":
        raise ConfigLintError(
            "memory.residency must be 'local_only' (memory is a local cache "
            f"of sanitized summaries; got {mem.residency!r}; CLAUDE.md rule 6)")
    if mem.enabled and mem.export_to_telemetry is not False:
        raise ConfigLintError(
            "memory.export_to_telemetry must be false (memory contents must "
            "never reach telemetry — only a counts-only MemoryRecord may; "
            "CLAUDE.md rule 6)")
    if mem.enabled and mem.ttl_hours <= 0:
        raise ConfigLintError(
            "memory.ttl_hours must be > 0 (enforced TTL; an unbounded memory "
            "cache defeats the residency claim; CLAUDE.md rule 6)")
    # Feature #6 semantic cache — same CCR-class guards (CLAUDE.md rule 6), plus
    # an enforced-TTL check CCR doesn't need to repeat (CCR's TTL has no
    # equivalent boot guard; this store's design gate calls it out explicitly —
    # see docs/architecture/specs/semantic-cache-residency-spec.md C5). Only
    # load-bearing when the cache is enabled — a drifted value on a disabled
    # cache does not fail the boot, mirroring the ccr guards above.
    sc = s.serving.semantic_cache
    if sc.enabled and sc.residency != "local_only":
        raise ConfigLintError(
            "semantic_cache.residency must be 'local_only' (a cache hit skips "
            f"the model entirely, so this is a local-only store; got {sc.residency!r})")
    if sc.enabled and sc.export_to_telemetry is not False:
        raise ConfigLintError(
            "semantic_cache.export_to_telemetry must be false (cache contents "
            "are cached responses and must never reach telemetry — only a "
            "counts-only CacheRecord may)")
    if sc.enabled and sc.ttl_hours <= 0:
        raise ConfigLintError(
            "semantic_cache.ttl_hours must be > 0 when enabled (enforced TTL, "
            f"not an unbounded retention liability; got {sc.ttl_hours})")

    errs = lint_settings(s)
    if errs:
        for e in errs:
            print(f"CONFIG_LINT: {e}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    enforce(load_settings())
    print("CONFIG_LINT: ok")
