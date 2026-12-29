"""B156: the periodic, observational liveness check of onboarded models
(app/apps/liveness.py). Every check goes through a fake httpx transport:
no real network, and every request the checker sends is recorded."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.apps.liveness import (
    ERROR_KINDS, LivenessChecker, LivenessTracker, check_one, target_from_row,
)

_ADMIN = {"email": "admin@routeforge.local", "password": "changeme"}


@dataclass
class _Row:
    slug: str
    endpoint: str = "http://m.test/v1"
    api_key_env: str | None = None
    stored_key: SecretStr | None = None
    role: str = "chat"
    guard_protocol: str | None = None
    enabled: bool = True


class _Registry:
    def __init__(self, rows):
        self.rows = list(rows)

    def enabled_onboarded_rows(self):
        return tuple(r for r in self.rows if r.enabled)


def _models(*ids: str) -> httpx.Response:
    return httpx.Response(200, json={"object": "list",
                                     "data": [{"id": i} for i in ids]})


class _Recorder:
    """A MockTransport whose answer can change between sweeps."""

    def __init__(self, answer):
        self.answer = answer
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)


def _checker(rows, rec: _Recorder, **kw) -> LivenessChecker:
    return LivenessChecker(_Registry(rows), LivenessTracker(),
                           transport=rec.transport, **kw)


def test_down_after_one_check_then_back_up():
    rec = _Recorder(lambda r: httpx.Response(503))
    ch = _checker([_Row("m1")], rec)
    asyncio.run(ch.sweep())
    e = ch.tracker.get("m1")
    assert e.state == "down" and e.consecutive_failures == 1
    assert e.last_error_kind == "http_5xx" and e.last_ok_at is None
    asyncio.run(ch.sweep())
    assert ch.tracker.get("m1").consecutive_failures == 2
    rec.answer = lambda r: _models("m1")
    asyncio.run(ch.sweep())
    e = ch.tracker.get("m1")
    assert e.state == "up" and e.consecutive_failures == 0
    assert e.last_error_kind is None and e.last_ok_at is not None
    assert e.last_checked_at == e.last_ok_at


def test_only_get_models_is_ever_sent():
    rec = _Recorder(lambda r: _models("m1", "m2"))
    ch = _checker([_Row("m1"), _Row("m2", endpoint="http://n.test/v1/")], rec)
    asyncio.run(ch.sweep())
    assert len(rec.requests) == 2
    for req in rec.requests:
        assert req.method == "GET"
        assert req.url.path.endswith("/models")
        assert "chat" not in req.url.path and "completions" not in req.url.path
        assert req.content == b""


def test_guard_jailbreak_row_falls_back_to_health_ready_get():
    def answer(r):
        return httpx.Response(404) if r.url.path.endswith("/models") else httpx.Response(200)
    rec = _Recorder(answer)
    ch = _checker([_Row("g", role="guard",
                        guard_protocol="nemoguard_jailbreak_detect")], rec)
    asyncio.run(ch.sweep())
    assert ch.tracker.get("g").state == "up"
    assert [(q.method, q.url.path) for q in rec.requests] == [
        ("GET", "/v1/models"), ("GET", "/v1/health/ready")]


def test_disabled_rows_are_not_checked_and_are_forgotten():
    rec = _Recorder(lambda r: httpx.Response(503))
    row = _Row("m1")
    ch = _checker([row], rec)
    asyncio.run(ch.sweep())
    assert ch.tracker.get("m1").state == "down"
    row.enabled = False
    asyncio.run(ch.sweep())
    assert ch.tracker.get("m1") is None
    assert len(rec.requests) == 1


def test_no_onboarded_models_means_no_requests():
    rec = _Recorder(lambda r: _models())
    ch = _checker([], rec)
    asyncio.run(ch.sweep())
    assert rec.requests == []
    assert ch.tracker.snapshot() == {}


@pytest.mark.parametrize("answer,kind", [
    (lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=r)), "timeout"),
    (lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused", request=r)), "connect"),
    (lambda r: httpx.Response(404), "http_4xx"),
    (lambda r: httpx.Response(502), "http_5xx"),
    (lambda r: httpx.Response(401), "auth"),
    (lambda r: httpx.Response(403), "auth"),
    (lambda r: httpx.Response(302, headers={"location": "http://x/"}), "bad_response"),
    (lambda r: httpx.Response(200, content=b"<html>"), "bad_response"),
    (lambda r: httpx.Response(200, json={"data": "nope"}), "bad_response"),
    (lambda r: _models("someone-else"), "model_not_served"),
])
def test_error_kinds_are_the_bounded_enum(answer, kind):
    rec = _Recorder(answer)
    ch = _checker([_Row("m1")], rec)
    asyncio.run(ch.sweep())
    e = ch.tracker.get("m1")
    assert e.state == "down" and e.last_error_kind == kind
    assert kind in ERROR_KINDS


def test_unknown_kind_is_coerced_to_bounded_value():
    t = LivenessTracker()
    t.record("m1", "http://user:pw@host failed")
    assert t.get("m1").last_error_kind == "bad_response"


def test_no_url_or_key_in_state_or_logs(caplog, monkeypatch):
    secret, env_secret = "sk-stored-SECRET-123", "sk-env-SECRET-456"
    monkeypatch.setenv("B156_KEY", env_secret)

    def answer(r):
        raise httpx.ConnectError(f"cannot reach {r.url} with {secret}", request=r)
    rec = _Recorder(answer)
    rows = [_Row("m1", endpoint="http://user:pw@a.test/v1",
                 stored_key=SecretStr(secret)),
            _Row("m2", endpoint="http://user:pw@b.test/v1", api_key_env="B156_KEY")]
    ch = _checker(rows, rec)
    caplog.set_level(logging.DEBUG)
    asyncio.run(ch.sweep())
    dumped = repr(ch.tracker.snapshot()) + repr([e.as_dict() for e in
                                                ch.tracker.snapshot().values()])
    dumped += repr(ch.targets())
    for needle in (secret, env_secret, "pw@", "a.test", "b.test"):
        assert needle not in dumped
        assert needle not in caplog.text
    assert {e.last_error_kind for e in ch.tracker.snapshot().values()} == {"connect"}


def test_key_resolution_matches_probe_endpoint(monkeypatch):
    monkeypatch.setenv("B156_SET", "env-key")
    monkeypatch.delenv("B156_UNSET", raising=False)
    rec = _Recorder(lambda r: _models("a", "b", "c", "d"))
    rows = [_Row("a", stored_key=SecretStr("stored-key"), api_key_env="B156_SET"),
            _Row("b", api_key_env="B156_SET"),
            _Row("c", api_key_env="B156_UNSET"),
            _Row("d")]
    ch = _checker(rows, rec, max_concurrency=1)
    asyncio.run(ch.sweep())
    auth = [q.headers.get("authorization") for q in rec.requests]
    assert sorted(auth, key=str) == sorted(
        ["Bearer stored-key", "Bearer env-key", None, None], key=str)
    assert target_from_row(rows[0]).api_key == "stored-key"
    assert target_from_row(rows[1]).api_key == "env-key"
    assert target_from_row(rows[2]).api_key is None


def test_concurrency_is_bounded():
    inflight = peak = 0

    async def handler(request):
        nonlocal inflight, peak
        inflight += 1
        peak = max(peak, inflight)
        await asyncio.sleep(0.02)
        inflight -= 1
        return _models(request.url.host.split(".")[0])

    rows = [_Row(f"m{i}", endpoint=f"http://m{i}.test/v1") for i in range(12)]
    ch = LivenessChecker(_Registry(rows), LivenessTracker(), max_concurrency=3,
                         transport=httpx.MockTransport(handler))
    asyncio.run(ch.sweep())
    assert peak == 3
    assert ch.tracker.count("up") == 12


def test_timeout_is_applied_to_the_client(monkeypatch):
    seen = {}
    real = httpx.AsyncClient

    def spy(**kw):
        seen.update(kw)
        return real(**kw)
    monkeypatch.setattr("app.apps.liveness.httpx.AsyncClient", spy)
    rec = _Recorder(lambda r: _models("m1"))
    asyncio.run(_checker([_Row("m1")], rec, timeout_s=2.5).sweep())
    assert seen["timeout"] == 2.5 and seen["follow_redirects"] is False


# --- app-level: observational only, /health, admin API, config ----------------


def _app_client(monkeypatch, enabled: bool) -> TestClient:
    monkeypatch.setenv("SP_MODEL_LIVENESS_ENABLED", "true" if enabled else "false")
    from app.main import create_app
    return TestClient(create_app())


def _onboard(client) -> None:
    from app.apps.probe import ProbeResult
    import app.api.admin_routes as ar

    async def _ok(*a, **k):
        return ProbeResult(True, "ok")
    orig, ar.probe_endpoint = ar.probe_endpoint, _ok
    try:
        assert client.post("/admin/login", json=_ADMIN).status_code == 200
        r = client.post("/admin/infra/models", json={
            "slug": "live-m", "display_name": "L", "tier": "cheap",
            "endpoint": "http://live-m.test/v1", "price_input": 0.1,
            "price_output": 0.1})
        assert r.status_code == 200 and r.json()["enabled"] is True
    finally:
        ar.probe_endpoint = orig


def test_disabled_config_starts_no_loop(monkeypatch):
    with _app_client(monkeypatch, enabled=False) as client:
        assert client.app.state.model_liveness_checker is None
        body = client.get("/health").json()
        assert body["models_unreachable"] is None
        assert body["model_liveness"] == "disabled"


def test_enabled_config_starts_the_loop(monkeypatch):
    calls = []

    async def _no_sweep(self):
        calls.append(1)
    monkeypatch.setattr(LivenessChecker, "sweep", _no_sweep)
    with _app_client(monkeypatch, enabled=True) as client:
        ch = client.app.state.model_liveness_checker
        assert ch is not None and ch.running
    assert not ch.running     # stopped at shutdown


def test_down_model_is_observational_only(monkeypatch):
    async def _no_sweep(self):
        return None
    real_sweep = LivenessChecker.sweep
    monkeypatch.setattr(LivenessChecker, "sweep", _no_sweep)
    with _app_client(monkeypatch, enabled=True) as client:
        _onboard(client)
        state = client.app.state
        reg, breaker = state.registry, state.breaker
        before_pool = [c.name for c in reg.effective_pool()]
        before_onprem = reg.has_healthy_onprem()
        before_health = client.get("/health")
        assert before_health.json()["models_unreachable"] == 0
        assert before_health.json()["model_liveness"] == "ok"

        # Only the newly onboarded model is down; the seeded test models answer.
        others = [r.slug for r in reg.enabled_onboarded_rows() if r.slug != "live-m"]
        rec = _Recorder(lambda r: httpx.Response(503) if r.url.host == "live-m.test"
                        else _models(*others))
        ch = LivenessChecker(reg, state.model_liveness, transport=rec.transport)
        asyncio.run(real_sweep(ch))
        assert state.model_liveness.get("live-m").state == "down"
        assert all(q.method == "GET" for q in rec.requests)
        assert "live-m.test" in {q.url.host for q in rec.requests}

        # Nothing that routing reads moved.
        assert [c.name for c in reg.effective_pool()] == before_pool
        assert reg.has_healthy_onprem() is before_onprem
        assert reg._rows["live-m"].enabled is True
        assert reg._rows["live-m"].probe_status == "healthy"
        assert breaker.state("live-m").state == "closed"
        assert breaker.state("live-m").consecutive_failures == 0

        # The DB row is untouched.
        rows = client.get("/admin/infra/models").json()
        row = next(r for r in rows if r["slug"] == "live-m")
        assert row["enabled"] is True and row["probe_status"] == "healthy"
        assert row["probe_error"] in (None, "ok")
        assert row["circuit"]["state"] == "closed"
        assert row["liveness"]["state"] == "down"
        assert row["liveness"]["last_error_kind"] == "http_5xx"
        assert row["liveness"]["consecutive_failures"] == 1
        assert row["liveness"]["last_ok_at"] is None

        # /health: a count only, same status code and `status`.
        after = client.get("/health")
        assert after.status_code == before_health.status_code == 200
        body = after.json()
        assert body["status"] == "ok"
        assert body["models_unreachable"] == 1
        assert body["model_liveness"] == "degraded"
        assert "live-m" in body["models"]          # routing view unchanged
        assert body["unavailable"] == before_health.json()["unavailable"]


def test_admin_liveness_is_null_when_check_is_off(monkeypatch):
    with _app_client(monkeypatch, enabled=False) as client:
        _onboard(client)
        rows = client.get("/admin/infra/models").json()
        assert all(r["liveness"] is None for r in rows)


def test_admin_liveness_unknown_before_first_check(monkeypatch):
    async def _no_sweep(self):
        return None
    monkeypatch.setattr(LivenessChecker, "sweep", _no_sweep)
    with _app_client(monkeypatch, enabled=True) as client:
        _onboard(client)
        row = next(r for r in client.get("/admin/infra/models").json()
                   if r["slug"] == "live-m")
        assert row["liveness"] == {"state": "unknown", "last_ok_at": None,
                                   "last_checked_at": None,
                                   "consecutive_failures": 0,
                                   "last_error_kind": None}


def test_metrics_gauge_counts_by_state():
    from app.obs import metrics
    if not metrics.AVAILABLE:
        pytest.skip("observability extra not installed")
    rec = _Recorder(lambda r: _models("up1") if "up1" in str(r.url) else httpx.Response(500))
    ch = _checker([_Row("up1", endpoint="http://up1.test/v1"),
                   _Row("dn1", endpoint="http://dn1.test/v1")], rec)
    asyncio.run(ch.sweep())
    from prometheus_client import REGISTRY
    get = lambda s: REGISTRY.get_sample_value(
        "routeforge_model_liveness_models", {"state": s})
    assert get("up") == 1 and get("down") == 1 and get("unknown") == 0
    text = metrics.render()[0].decode()
    assert "dn1" not in text and "up1" not in text


@pytest.mark.parametrize("block,needle", [
    ({"enabled": "yes"}, "model_liveness.enabled"),
    ({"interval_s": 1}, "model_liveness.interval_s"),
    ({"timeout_s": 0}, "model_liveness.timeout_s"),
    ({"interval_s": 30, "timeout_s": 30}, "must be below interval_s"),
    ({"max_concurrency": 0}, "model_liveness.max_concurrency"),
    ({"max_concurrency": True}, "model_liveness.max_concurrency"),
    ({"bogus": 1}, "model_liveness.bogus is not a known key"),
])
def test_lint_names_bad_model_liveness(block, needle):
    from app.config.lint import _model_liveness_errors
    from app.config.schema import ModelLivenessCfg
    errs = _model_liveness_errors(ModelLivenessCfg(**block))
    assert errs and all(e.startswith("MODEL_LIVENESS_INVALID") for e in errs)
    assert any(needle in e for e in errs)


def test_default_config_lints_clean_and_is_owned_by_serving():
    from app.config.lint import OWNED_KEYS, _model_liveness_errors
    from app.config.loader import load_settings
    s = load_settings()
    assert _model_liveness_errors(s.serving.model_liveness) == []
    assert s.serving.model_liveness.interval_s == 300
    assert s.serving.model_liveness.timeout_s == 5
    assert s.serving.model_liveness.max_concurrency == 4
    assert "model_liveness" in OWNED_KEYS["serving"]
    assert all("model_liveness" not in ks for f, ks in OWNED_KEYS.items()
               if f != "serving")


def test_env_override(monkeypatch):
    from app.config.loader import load_settings
    monkeypatch.setenv("SP_MODEL_LIVENESS_ENABLED", "true")
    assert load_settings().serving.model_liveness.enabled is True
    monkeypatch.setenv("SP_MODEL_LIVENESS_ENABLED", "false")
    assert load_settings().serving.model_liveness.enabled is False
    monkeypatch.setenv("SP_MODEL_LIVENESS_ENABLED", "maybe")
    assert load_settings().serving.model_liveness.enabled == "maybe"
