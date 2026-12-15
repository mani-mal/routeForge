"""B143b: a token's workload and alias scope, enforced on /v1 at the HTTP boundary.

The recording backend proves a refused request never reached a model.
"""
from __future__ import annotations

import pytest

from tests._litellm_fake import CALLS
from tests.conftest import v1_error
from tests.onboarding.harness import add_model, install_dual_fake, onboard
from tests.test_admin_api import _login
from tests.test_outcome_hooks import HELLO, _client, _only, _outcomes

MEMORY = "svc.memory"
PLANNER = "svc.planner"
APP = "scoped-app"
WL = "x-routeforge-workload"


def _bearer(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


@pytest.fixture(autouse=True)
def _calls(monkeypatch):
    install_dual_fake(monkeypatch)
    CALLS.clear()
    yield
    CALLS.clear()


@pytest.fixture
def c():
    with _client() as client:
        add_model(client, "slug-a")
        add_model(client, "slug-b")
        onboard(client, APP)
        _login(client)
        r = client.put(f"/admin/applications/{APP}/policy", json={
            "model_aliases": {MEMORY: "slug-a", PLANNER: "slug-b"}})
        assert r.status_code == 200, r.text
        r = client.post(f"/admin/applications/{APP}/tokens", json={
            "name": "scoped", "workload": "memory", "allowed_aliases": [MEMORY]})
        assert r.status_code in (200, 201), r.text
        client.scoped = _bearer(r.json()["token"])
        client.cookies.clear()
        yield client


def _chat(c, payload, headers=None):
    return c.post("/v1/chat/completions",
                  headers={**c.scoped, **(headers or {})}, json=payload)


def test_scoped_token_served_with_token_workload(c):
    r = _chat(c, {**HELLO, "model": MEMORY})
    assert r.status_code == 200, r.text
    row = _only(c)
    assert row.workload == "memory" and row.workload_source == "token"


def test_matching_workload_header_is_served(c):
    assert _chat(c, {**HELLO, "model": MEMORY}, {WL: "Memory"}).status_code == 200
    assert _only(c).workload_source == "token"


@pytest.mark.parametrize("header", ["planner", "Bad Tag!"])
def test_other_or_invalid_workload_header_is_refused(c, header):
    r = _chat(c, {**HELLO, "model": MEMORY}, {WL: header})
    assert r.status_code == 403, r.text
    assert v1_error(r)["code"] == "workload_mismatch"
    assert CALLS == [] and _outcomes(c) == []


@pytest.mark.parametrize("meta", [{"workload": "planner"}, {"workload": 5}, "x"])
def test_other_or_invalid_metadata_workload_is_refused(c, meta):
    r = _chat(c, {**HELLO, "model": MEMORY, "metadata": meta})
    assert r.status_code == 403, r.text
    assert v1_error(r)["code"] == "workload_mismatch"
    assert CALLS == []


def test_matching_metadata_workload_is_served(c):
    r = _chat(c, {**HELLO, "model": MEMORY, "metadata": {"workload": "memory"}})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("model", [PLANNER, "auto", "slug-a"])
def test_model_outside_allowed_aliases_is_refused(c, model):
    r = _chat(c, {**HELLO, "model": model})
    assert r.status_code == 403, r.text
    assert v1_error(r)["code"] == "model_not_allowed"
    assert CALLS == [] and _outcomes(c) == []


def test_stream_request_is_enforced_too(c):
    r = _chat(c, {**HELLO, "model": "auto", "stream": True})
    assert r.status_code == 403, r.text
    assert v1_error(r)["code"] == "model_not_allowed"
    assert CALLS == []


def test_second_request_via_auth_cache_is_still_enforced(c):
    assert _chat(c, {**HELLO, "model": MEMORY}).status_code == 200
    assert len(c.app.state.auth_cache) >= 1
    r = _chat(c, {**HELLO, "model": PLANNER})
    assert r.status_code == 403 and v1_error(r)["code"] == "model_not_allowed"
    r = _chat(c, {**HELLO, "model": MEMORY}, {WL: "planner"})
    assert r.status_code == 403 and v1_error(r)["code"] == "workload_mismatch"


def test_models_lists_only_allowed_aliases(c):
    for _ in range(2):  # the second hit comes from the auth cache
        r = c.get("/v1/models", headers=c.scoped)
        assert r.status_code == 200
        assert [m["id"] for m in r.json()["data"]] == [MEMORY]


def test_unscoped_token_unchanged(c):
    _login(c)
    r = c.post(f"/admin/applications/{APP}/tokens", json={"name": "plain"})
    plain = _bearer(r.json()["token"])
    c.cookies.clear()
    for model in (PLANNER, "auto", "slug-a"):
        assert c.post("/v1/chat/completions", headers=plain,
                      json={**HELLO, "model": model}).status_code == 200
    ids = {m["id"] for m in c.get("/v1/models", headers=plain).json()["data"]}
    assert {MEMORY, PLANNER} <= ids
    r = c.post("/v1/chat/completions", headers={**plain, WL: "anything"},
               json={**HELLO, "model": "auto"})
    assert r.status_code == 200
    sources = {o.workload_source for o in _outcomes(c)}
    assert sources == {"none", "client"}


def test_removed_alias_does_not_fall_through_to_a_same_named_slug(c):
    add_model(c, MEMORY)  # a raw slug with the alias's own name
    _login(c)
    r = c.put(f"/admin/applications/{APP}/policy", json={"reset": ["model_aliases"]})
    assert r.status_code == 200, r.text
    c.cookies.clear()
    CALLS.clear()
    r = _chat(c, {**HELLO, "model": MEMORY})
    assert r.status_code == 403 and v1_error(r)["code"] == "model_not_allowed"
    assert CALLS == []
    assert c.get("/v1/models", headers=c.scoped).json()["data"] == []


def _fb(c, headers, **body):
    return c.post("/v1/feedback", headers=headers,
                  json={"score_name": "route_correct", "value": 1, **body})


def test_feedback_scope(c):
    assert _chat(c, {**HELLO, "model": MEMORY}).status_code == 200
    mine = _only(c).request_id
    _login(c)
    plain = _bearer(c.post(f"/admin/applications/{APP}/tokens",
                           json={"name": "plain"}).json()["token"])
    c.cookies.clear()
    assert c.post("/v1/chat/completions", headers={**plain, WL: "planner"},
                  json={**HELLO, "model": PLANNER}).status_code == 200
    other = next(o.request_id for o in _outcomes(c) if o.workload == "planner")
    # in scope: accepted
    r = _fb(c, c.scoped, request_id=mine)
    assert r.status_code == 200 and r.json()["recorded"] is True
    # another workload's outcome: refused, nothing recorded for it
    r = _fb(c, c.scoped, request_id=other)
    assert r.status_code == 403 and v1_error(r)["code"] == "workload_mismatch"
    # a bare trace_id cannot be tied to an in-scope outcome
    r = _fb(c, c.scoped, trace_id="a" * 32)
    assert r.status_code == 403 and v1_error(r)["code"] == "workload_mismatch"
    # unscoped token unchanged
    assert _fb(c, plain, request_id=other).json()["recorded"] is True
    assert _fb(c, plain, trace_id="a" * 32).status_code == 200


# --- final review: the Langfuse target of a scoped token's feedback ----------

def _spy_scores(monkeypatch):
    import app.api.routes as routes
    posted: list[tuple] = []

    async def _post(lf, trace_id, name, value, comment=None):
        posted.append((trace_id, name))
        return True

    async def _cfg(*a, **k):
        return None

    monkeypatch.setattr(routes, "post_score", _post)
    monkeypatch.setattr(routes, "ensure_score_config", _cfg)
    return posted


def _with_trace(monkeypatch, trace_id):
    """Give every found outcome a Langfuse trace id (none is exported in tests)."""
    import types

    import app.api.routes as routes
    orig = routes._find_outcome_safe

    async def _find(*a, **k):
        o = await orig(*a, **k)
        if o is None:
            return None
        d = {k: getattr(o, k) for k in ("request_id", "workload", "requested_alias")}
        return types.SimpleNamespace(**d, trace_id=trace_id)

    monkeypatch.setattr(routes, "_find_outcome_safe", _find)


def test_scoped_feedback_cannot_redirect_to_another_trace(c, monkeypatch):
    assert _chat(c, {**HELLO, "model": MEMORY}).status_code == 200
    mine = _only(c).request_id
    posted = _spy_scores(monkeypatch)
    _with_trace(monkeypatch, "b" * 32)
    # in-scope request_id + someone else's trace_id: refused before any write/post
    r = _fb(c, c.scoped, request_id=mine, trace_id="a" * 32, corrected_output="x")
    assert r.status_code == 403 and v1_error(r)["code"] == "workload_mismatch"
    assert posted == []
    # the verified outcome's own trace_id is accepted, and is the only target
    r = _fb(c, c.scoped, request_id=mine, trace_id="b" * 32, corrected_output="x")
    assert r.status_code == 200 and r.json()["stored"] is True
    assert {t for t, _ in posted} == {"b" * 32}
    # omitted trace_id also resolves to the outcome's own
    posted.clear()
    assert _fb(c, c.scoped, request_id=mine).status_code == 200
    assert {t for t, _ in posted} == {"b" * 32}


def test_unscoped_feedback_may_still_name_any_trace(c, monkeypatch):
    _login(c)
    plain = _bearer(c.post(f"/admin/applications/{APP}/tokens",
                           json={"name": "plain"}).json()["token"])
    c.cookies.clear()
    posted = _spy_scores(monkeypatch)
    assert _fb(c, plain, trace_id="a" * 32).status_code == 200
    assert {t for t, _ in posted} == {"a" * 32}


def test_alias_only_scoped_feedback(c):
    _login(c)
    alias_only = _bearer(c.post(f"/admin/applications/{APP}/tokens", json={
        "name": "aliasonly", "allowed_aliases": [MEMORY]}).json()["token"])
    plain = _bearer(c.post(f"/admin/applications/{APP}/tokens",
                           json={"name": "plain"}).json()["token"])
    c.cookies.clear()
    assert c.post("/v1/chat/completions", headers=alias_only,
                  json={**HELLO, "model": MEMORY}).status_code == 200
    assert c.post("/v1/chat/completions", headers=plain,
                  json={**HELLO, "model": PLANNER}).status_code == 200
    rows = {o.requested_alias: o.request_id for o in _outcomes(c)}
    r = _fb(c, alias_only, request_id=rows[MEMORY])
    assert r.status_code == 200 and r.json()["recorded"] is True
    r = _fb(c, alias_only, request_id=rows[PLANNER])
    assert r.status_code == 403 and v1_error(r)["code"] == "model_not_allowed"
