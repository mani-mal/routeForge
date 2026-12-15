"""B140: the CLIENT's `x-routeforge-session` reaches on-prem backend calls as
headers (so an operator's serving router keeps a session on one replica) and
nowhere else. Driven through /v1/chat/completions with the recording LiteLLM
fake; assertions are on what the backend call actually received (CALLS)."""
from __future__ import annotations

import json
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("opentelemetry.sdk.trace")
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import app.main as main_mod
import app.obs.otel as otel
from app.config.loader import load_settings
from app.gateway.backends import litellm_backend
from app.main import create_app
from tests._litellm_fake import CALLS
from tests.onboarding.harness import disable_seeded_models, install_dual_fake, onboard
from tests.test_outcome_hooks import DEMO, HELLO

SID = "s-123"
NAMES = ["x-routeforge-session", "X-SMG-Routing-Key", "X-Dynamo-Session-ID"]


def _key_of(call, names=NAMES):
    """The one opaque key every configured header carries (never the raw id)."""
    vals = {call["extra_headers"][n] for n in names}
    assert set(call["extra_headers"]) == set(names)
    assert len(vals) == 1
    key = vals.pop()
    assert key != SID and SID not in json.dumps(call, default=str)
    assert len(key) == 32
    return key


def _settings_patch(monkeypatch, *, azure: bool = False, **onprem):
    def _load():
        s = load_settings()
        providers = dict(s.serving.providers)
        providers["onprem"] = providers["onprem"].model_copy(update=onprem)
        if azure:
            providers["azure"] = providers["azure"].model_copy(update={"enabled": True})
        return s.model_copy(update={
            "serving": s.serving.model_copy(update={"providers": providers})})
    monkeypatch.setattr(main_mod, "load_settings", _load)


@contextmanager
def _client():
    with TestClient(create_app(), raise_server_exceptions=False) as c:
        yield c


def _post(c, session=SID, extra=None):
    headers = dict(DEMO)
    if session is not None:
        headers["x-routeforge-session"] = session
    return c.post("/v1/chat/completions", headers=headers, json={**HELLO, **(extra or {})})


def test_onprem_call_carries_the_three_default_headers(monkeypatch):
    install_dual_fake(monkeypatch)
    CALLS.clear()
    with _client() as c:
        assert _post(c).status_code == 200
    _key_of(CALLS[-1])
    assert "user" not in CALLS[-1]


def test_no_session_header_means_no_headers_and_no_user(monkeypatch):
    install_dual_fake(monkeypatch)
    CALLS.clear()
    with _client() as c:
        assert _post(c, session=None).status_code == 200
    assert "extra_headers" not in CALLS[-1]
    assert "user" not in CALLS[-1]


def test_invalid_session_value_is_not_forwarded(monkeypatch):
    install_dual_fake(monkeypatch)
    CALLS.clear()
    with _client() as c:
        assert _post(c, session="bad value with spaces!").status_code == 200
    assert "extra_headers" not in CALLS[-1]
    assert "user" not in CALLS[-1]


def test_server_derived_session_is_never_forwarded(monkeypatch):
    # Derivation is on by default for headerless requests (trace grouping only).
    install_dual_fake(monkeypatch)
    CALLS.clear()
    with _client() as c:
        assert _post(c, session=None).status_code == 200
    assert "extra_headers" not in CALLS[-1]


def test_user_field_when_enabled(monkeypatch):
    _settings_patch(monkeypatch, session_user_field=True)
    install_dual_fake(monkeypatch)
    CALLS.clear()
    with _client() as c:
        assert _post(c).status_code == 200
    assert CALLS[-1]["user"] == _key_of(CALLS[-1])


def test_empty_header_list_forwards_no_headers(monkeypatch):
    _settings_patch(monkeypatch, session_headers=[])
    install_dual_fake(monkeypatch)
    CALLS.clear()
    with _client() as c:
        assert _post(c).status_code == 200
    assert not CALLS[-1].get("extra_headers")
    assert "user" not in CALLS[-1]


def test_custom_header_names(monkeypatch):
    _settings_patch(monkeypatch, session_headers=["X-My-Affinity"])
    install_dual_fake(monkeypatch)
    CALLS.clear()
    with _client() as c:
        assert _post(c).status_code == 200
    assert _key_of(CALLS[-1], ["X-My-Affinity"])


def test_cloud_failover_after_onprem_failure_never_gets_the_session(monkeypatch):
    _settings_patch(monkeypatch, azure=True)
    seen: list[tuple[str, dict]] = []

    async def _call(model, call):
        seen.append((model, dict(call)))
        if call.get("api_base"):           # every on-prem endpoint is down
            raise ConnectionRefusedError("down")
        return litellm_backend_response()

    def litellm_backend_response():
        from tests._litellm_fake import make_response
        return make_response(content="from cloud")

    monkeypatch.setattr(litellm_backend, "_acompletion", _call)
    with _client() as c:
        r = _post(c)
        assert r.status_code == 200, r.text
        assert r.json()["choices"][0]["message"]["content"] == "from cloud"
    onprem = [call for _, call in seen if call.get("api_base")]
    cloud = [call for _, call in seen if not call.get("api_base")]
    assert onprem and cloud
    assert all(_key_of(c) for c in onprem)
    for c_ in cloud:
        assert "extra_headers" not in c_ and "user" not in c_


@pytest.mark.parametrize("mode", ["stream_unverified", "incremental_verify"])
def test_streaming_onprem_call_carries_the_headers(monkeypatch, mode):
    install_dual_fake(monkeypatch)
    CALLS.clear()
    with _client() as c:
        app = onboard(c, f"b140-{mode}", stream_mode=mode)
        with c.stream("POST", "/v1/chat/completions",
                      headers={**app.headers, "x-routeforge-session": SID},
                      json={**HELLO, "stream": True}) as r:
            assert r.status_code == 200
            "".join(r.iter_text())
    assert CALLS[-1]["stream"] is True
    _key_of(CALLS[-1])


def _mem(monkeypatch):
    mem = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otel.RedactingSpanExporter(mem)))
    monkeypatch.setattr(otel, "_provider", provider)
    return mem


def _root_attrs(mem):
    spans = [s for s in mem.get_finished_spans() if s.name == "serving.request"]
    return dict(spans[-1].attributes)


def test_trace_flag_true_when_forwarded_and_never_holds_the_id(monkeypatch):
    mem = _mem(monkeypatch)
    install_dual_fake(monkeypatch)
    with _client() as c:
        assert _post(c).status_code == 200
    attrs = _root_attrs(mem)
    assert attrs["sp.backend_session_forwarded"] is True
    # (`session.id` is the pre-existing Langfuse session stamp, not this feature.)
    assert SID not in json.dumps({k: v for k, v in attrs.items()
                                  if k.startswith("sp.")}, default=str)


def test_trace_flag_false_without_a_session(monkeypatch):
    mem = _mem(monkeypatch)
    install_dual_fake(monkeypatch)
    with _client() as c:
        assert _post(c, session=None).status_code == 200
    assert _root_attrs(mem)["sp.backend_session_forwarded"] is False


def test_trace_flag_false_when_headers_off(monkeypatch):
    _settings_patch(monkeypatch, session_headers=[])
    mem = _mem(monkeypatch)
    install_dual_fake(monkeypatch)
    with _client() as c:
        assert _post(c).status_code == 200
    assert _root_attrs(mem)["sp.backend_session_forwarded"] is False


def test_config_lint_refuses_an_invalid_header_name():
    import copy
    from app.config.lint import lint_settings
    s = copy.deepcopy(load_settings())
    assert lint_settings(s) == []
    s.serving.providers["onprem"].session_headers = ["bad header"]
    assert any("SESSION_HEADER_INVALID" in e for e in lint_settings(s))
    s.serving.providers["onprem"].session_headers = ["X-Ok", ""]
    assert any("SESSION_HEADER_INVALID" in e for e in lint_settings(s))


def test_defaults_are_exactly_the_documented_ones():
    p = load_settings().serving.providers["onprem"]
    assert p.session_headers == ["x-routeforge-session", "X-SMG-Routing-Key",
                                 "X-Dynamo-Session-ID"]
    assert p.session_user_field is False


def test_key_is_application_scoped_and_stable(monkeypatch):
    from app.gateway.session_forward import session_affinity_key
    install_dual_fake(monkeypatch)
    CALLS.clear()
    keys = {}
    with _client() as c:
        a = onboard(c, "b140-app-a")
        b = onboard(c, "b140-app-b")
        for name, app in (("a", a), ("a2", a), ("b", b)):
            r = c.post("/v1/chat/completions",
                       headers={**app.headers, "x-routeforge-session": SID}, json=HELLO)
            assert r.status_code == 200
            keys[name] = _key_of(CALLS[-1])
    assert keys["a"] == keys["a2"]            # same app + session: stable
    assert keys["a"] != keys["b"]             # other app, same session: distinct
    assert keys["a"] == session_affinity_key("b140-app-a", SID)


def test_fully_failed_request_trace_carries_the_flag(monkeypatch):
    mem = _mem(monkeypatch)

    async def _down(model, call):
        raise ConnectionRefusedError("down")

    monkeypatch.setattr(litellm_backend, "_acompletion", _down)
    with _client() as c:
        assert _post(c).status_code == 502
    attrs = _root_attrs(mem)
    assert attrs["sp.status"] == "error"
    assert attrs["sp.backend_session_forwarded"] is True


def test_fully_failed_request_without_session_has_no_flag(monkeypatch):
    mem = _mem(monkeypatch)

    async def _down(model, call):
        raise ConnectionRefusedError("down")

    monkeypatch.setattr(litellm_backend, "_acompletion", _down)
    with _client() as c:
        assert _post(c, session=None).status_code == 502
    assert not _root_attrs(mem).get("sp.backend_session_forwarded")


@pytest.mark.parametrize("bad", ["Authorization", "HOST", "content-length", "Content-Type",
                                 "transfer-encoding", "Connection", "Cookie", "api-key",
                                 "X-API-Key", "proxy-authorization"])
def test_config_lint_refuses_reserved_session_headers(bad):
    import copy
    from app.config.lint import lint_settings
    s = copy.deepcopy(load_settings())
    s.serving.providers["onprem"].session_headers = ["x-routeforge-session", bad]
    assert any("SESSION_HEADER_RESERVED" in e for e in lint_settings(s))


def test_config_lint_refuses_duplicate_session_headers_case_insensitively():
    import copy
    from app.config.lint import lint_settings
    s = copy.deepcopy(load_settings())
    s.serving.providers["onprem"].session_headers = ["X-Key", "x-key"]
    assert any("SESSION_HEADER_DUPLICATE" in e for e in lint_settings(s))
