"""Guard feasibility: one guard model against a request's placement."""
import asyncio

from app.apps import store
from app.apps.db import Database
from app.apps.registry import ModelRegistry
from app.config.loader import load_settings
from app.config.schema import PoolCandidate
from app.models import ExecutionPolicyContext
from app.policy.feasible import (
    REGION_NOT_ALLOWED, guard_feasibility)

S = load_settings()


def _cand(provider="onprem", name="g1", region="eu", retention="none",
          raw="true"):
    return PoolCandidate(name=name, provider=provider, tier="cheap",
                         region=region, prompt_retention=retention,
                         accepts_raw_sensitive=raw)


def _ctx(*, providers=("onprem", "azure"), onprem_only=False,
         allowed_regions=None, requested_model=None, tenant="acme"):
    return ExecutionPolicyContext(
        request_id="r", tenant_id=tenant, sensitivity="public",
        onprem_only=onprem_only, allowed_providers=frozenset(providers),
        allowed_models=frozenset(), allowed_regions=allowed_regions,
        requested_model=requested_model, max_cost_usd=1.0, max_latency_ms=1000,
        risk_class="low", require_verification=False, detected_entities=[],
        redaction_map_id="m")


def _registry(allowed_app_ids):
    async def build():
        db = Database(url="sqlite+aiosqlite://")
        await db.ensure_ready()
        async with db.session() as s:
            await store.upsert_onboarded(
                s, "g1", display_name="G", provider="onprem", tier="cheap",
                price_input=0.01, price_output=0.01, endpoint="http://g/v1",
                enabled=True, role="guard", guard_protocol="llama_guard",
                allowed_app_ids=allowed_app_ids)
            await s.commit()
        reg = ModelRegistry(S)
        await reg.refresh(db)
        return reg
    return asyncio.run(build())


def test_onprem_only_ctx_rejects_cloud_guard():
    ctx = _ctx(providers=("onprem",), onprem_only=True)
    assert guard_feasibility(_cand("azure"), enabled=True, ctx=ctx,
                             registry=None) == "placement"


def test_onprem_guard_permitted_for_onprem_only():
    ctx = _ctx(providers=("onprem",), onprem_only=True)
    assert guard_feasibility(_cand(), enabled=True, ctx=ctx,
                             registry=None) is None


def test_region_requirement_rejects():
    ctx = _ctx(allowed_regions=frozenset({"us"}))
    assert guard_feasibility(_cand(region="eu"), enabled=True, ctx=ctx,
                             registry=None) == REGION_NOT_ALLOWED


def test_app_allowlist_rejects():
    reg = _registry(["other"])
    assert guard_feasibility(_cand(), enabled=True, ctx=_ctx(tenant="acme"),
                             registry=reg) == "app_not_allowed"
    assert guard_feasibility(_cand(), enabled=True, ctx=_ctx(tenant="other"),
                             registry=reg) is None


def test_disabled_rejects():
    assert guard_feasibility(_cand(), enabled=False, ctx=_ctx(),
                             registry=None) == "disabled"


def test_request_pin_ignored():
    ctx = _ctx(requested_model="other")
    assert guard_feasibility(_cand(), enabled=True, ctx=ctx,
                             registry=None) is None


def test_onprem_only_overrides_inconsistent_allowed_providers():
    ctx = _ctx(providers=("onprem", "azure"), onprem_only=True)
    assert guard_feasibility(_cand("azure"), enabled=True, ctx=ctx,
                             registry=None) == "placement"
    assert guard_feasibility(_cand(), enabled=True, ctx=ctx,
                             registry=None) is None
