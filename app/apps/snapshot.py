"""P3a: the content-free config snapshot `GET /admin/config-snapshot` serves
(spec §4) -- everything a routing decision reads, and nothing else.

Read-only. Built from the live settings, registry rows, app policies, quality
overrides and signals so the offline simulator (`app/eval/scenario.py`) can
rebuild the SAME eligibility and routing inputs without touching the
deployment. Content-free and secret-free BY CONSTRUCTION: every field is
listed explicitly below -- nothing is dumped wholesale except the routing,
pricing and policy config sections, which hold no secrets, plus the four
deployment posture values in `SERVING_POLICY_FIELDS` (not secrets). Excluded: endpoint
URLs, `api_key_env`, `api_key_enc` (B68: a stored endpoint key, write-only),
`serving.observability` (Langfuse), `pii_exempt_patterns`
(operator regexes), `content_guard` (operator patterns and judge policy
text), custom recognizers, and per-app credential columns.
"""
from __future__ import annotations

import dataclasses
import datetime as dt

from sqlalchemy import select

from app.apps import store
from app.apps.models import AppSensitivityRule
from app.apps.policy import AppPolicyView, policy_view_from

SCHEMA = "routeforge.config-snapshot/v1"

_ONBOARDED_FIELDS = ("slug", "display_name", "provider", "tier", "quality",
                     "price_input", "price_output", "price_cached_input",
                     "enabled", "allowed_app_ids", "region", "prompt_retention",
                     "accepts_raw_sensitive", "context_window",
                     # B66: capacity the operator stated for the offline
                     # simulator. `max_concurrent` is B82's enforced limit (the
                     # simulator reads it as `max_concurrency`); the other three
                     # are declaration-only. Snapshots exported before B66 lack
                     # all four and stay loadable.
                     "max_concurrent", "declared_requests_per_minute", "declared_tokens_per_minute",
                     "declared_output_tokens_per_minute",
                     # B81: declared reasoning-effort levels (null = not
                     # declared). Snapshots from before B81 lack it.
                     "reasoning_efforts")
_PROVIDER_FIELDS = ("enabled", "region", "prompt_retention", "accepts_raw_sensitive")
#: The deployment posture defaults and ceilings `compile_policy` reads from
#: `settings.serving` (env-overridable via SP_* in `app/config/loader.py`).
#: Not secrets. Without them the simulator would compile every app under the
#: CLI machine's local posture instead of the deployment's.
SERVING_POLICY_FIELDS = ("pii_detection", "allow_app_pii_downgrade",
                         "default_policy_mode", "allow_app_passthrough",
                         # B69: the tool-argument bar's deployment values, so
                         # the simulator compiles with this deployment's.
                         "tool_args_min_score", "tool_args_bar_types",
                         # B122: the risk_min_score ceiling, so an app's
                         # stored value compiles as it does on the deployment.
                         "max_risk_min_score")
#: The subset a snapshot MUST carry. Snapshots exported before B69 lack the
#: two tool-argument keys; they stay loadable (the simulator then uses the
#: schema defaults -- the bar is rewriting-only and never affects routing).
SERVING_POLICY_REQUIRED = SERVING_POLICY_FIELDS[:4]
#: Operator-written patterns and policy text: content, never exported.
_EXCLUDED_POLICY_FIELDS = frozenset({"pii_exempt_patterns", "content_guard"})


def _jsonable(value):
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    return value


def _policy_value(name: str, value):
    # Floors travel as the {workload: floor} map the admin API shows.
    if name == "quality_floors" and value is not None:
        return dict(value)
    # B81: the effort table travels as the {workload: level} map too.
    if name == "reasoning_effort_workloads" and value is not None:
        from app.routing.effort import workload_map  # lazy: avoid import cycle
        mapped = workload_map(value)
        return mapped if isinstance(mapped, dict) else repr(mapped)
    return _jsonable(value)


def policy_dict(view: AppPolicyView) -> dict:
    """Every `AppPolicyView` field except the excluded ones; sets become
    sorted lists. Shared with the simulator's tests as the one spelling."""
    return {f.name: _policy_value(f.name, getattr(view, f.name))
            for f in dataclasses.fields(view)
            if f.name not in _EXCLUDED_POLICY_FIELDS}


def _quality_entries(overrides: dict) -> list[dict]:
    rows = [{"model": model, "workload": workload, "score": q.score, "set_id": q.set_id}
            for (model, workload), q in overrides.items()]
    return sorted(rows, key=lambda r: (r["model"], r["workload"] or ""))


def _bound_entries(bounds: dict) -> list[dict]:
    rows = [{"model": model, "workload": workload, "lower": lower, "set_id": set_id}
            for (model, workload), (lower, set_id) in bounds.items()]
    return sorted(rows, key=lambda r: (r["model"], r["workload"] or ""))


async def _rules(session, app_id: str) -> list[dict]:
    stmt = (select(AppSensitivityRule)
            .where(AppSensitivityRule.application_id == app_id)
            .order_by(AppSensitivityRule.position))
    return [{"entities": sorted(r.entities), "sensitivity": r.sensitivity,
             "risk_class": r.risk_class, "residency": r.residency,
             "require_verification": bool(r.require_verification)}
            for r in (await session.execute(stmt)).scalars()]


async def build_config_snapshot(session, *, settings, registry, quality, signals,
                                now: dt.datetime) -> dict:
    onboarded = []
    for r in await store.list_onboarded(session):
        if (getattr(r, "role", None) or "chat") == "guard":
            continue   # a guard row is never routed; the snapshot is the routable pool
        row = {k: getattr(r, k) for k in _ONBOARDED_FIELDS}
        row["enabled"] = bool(row["enabled"])
        row["allowed_app_ids"] = (list(row["allowed_app_ids"])
                                  if row["allowed_app_ids"] else None)
        onboarded.append(row)
    apps = []
    for a in await store.list_applications(session):
        full = await store.get_application_with_policy(session, a.id)
        if full is None:          # deleted between the list and this read
            continue
        apps.append({"application_id": a.id, "name": a.name,
                     "policy": policy_dict(policy_view_from(full)),
                     "sensitivity_rules": await _rules(session, a.id)})
    customer, calibrated = quality.override_maps()
    providers = {name: {k: getattr(cfg, k) for k in _PROVIDER_FIELDS}
                 for name, cfg in settings.serving.providers.items()}
    return {
        "schema": SCHEMA,
        "generated_at": now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "routing_policy_version": settings.routing_policy_version,
        "registry_version": registry.registry_version(),
        "settings": {
            "routing": settings.routing.model_dump(mode="json"),
            "pricing": settings.pricing.model_dump(mode="json"),
            "policy": settings.policy.model_dump(mode="json"),
            "providers": providers,
            "serving_policy": {k: _jsonable(getattr(settings.serving, k))
                               for k in SERVING_POLICY_FIELDS},
        },
        "onboarded": sorted(onboarded, key=lambda o: o["slug"]),
        "apps": sorted(apps, key=lambda x: x["application_id"]),
        "quality": {"customer": _quality_entries(customer),
                    "calibrated": _quality_entries(calibrated),
                    "bounds": _bound_entries(quality.bounds_map())},
        "signals": signals.snapshot(),
    }
