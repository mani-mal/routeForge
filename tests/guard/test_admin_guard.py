"""Admin API for the content guard: policy writes, guard-role onboarding, lint."""
import asyncio

import pytest

from app.apps.policy import AppPolicyView
from app.apps.probe import ProbeResult

_ADMIN = {"email": "admin@routeforge.local", "password": "changeme"}
_RULE = {"id": "r1", "kind": "keyword", "value": "falcon", "category": "secret"}
_GUARD_ROW = {"slug": "lg", "display_name": "LG", "tier": "cheap", "role": "guard",
              "guard_protocol": "llama_guard", "endpoint": "http://lg/v1",
              "price_input": 0.0, "price_output": 0.0}
_CHAT_ROW = {"slug": "chat1", "display_name": "C", "tier": "cheap",
             "endpoint": "http://chat/v1", "price_input": 0.0, "price_output": 0.0}


async def _ok(*a, **k):
    return ProbeResult(True, "ok")


@pytest.fixture
def adm(client, monkeypatch):
    monkeypatch.setattr("app.api.admin_routes.probe_endpoint", _ok)
    assert client.post("/admin/login", json=_ADMIN).status_code == 200
    client.post("/admin/applications", json={"id": "g1", "name": "G1"})
    return client


def _put(c, guard, app="g1", **extra):
    return c.put(f"/admin/applications/{app}/policy",
                 json={"content_guard": guard, **extra})


def _det(mode="enforce", rules=(_RULE,)):
    return {"mode": mode, "deterministic": {"rules": list(rules)}}


def _reason(r):
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail.startswith("CONTENT_GUARD_INVALID: "), detail
    return detail.split(": ", 1)[1].split(";")[0].strip()


def _stored(c, app="g1"):
    return c.get(f"/admin/applications/{app}").json()["policy"]


def test_put_valid_guard_roundtrips_and_effective_shows_mode(adm):
    r = _put(adm, _det())
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["content_guard"] == _det()
    eff = r.json()["effective"]
    assert eff["content_guard_mode"] == "enforce"
    assert eff["content_guard_layers"] == ["deterministic"]
    assert _stored(adm)["content_guard"] == _det()


def test_effective_defaults_off(adm):
    eff = adm.get("/admin/applications/g1").json()["effective"]
    assert eff["content_guard_mode"] == "off"
    assert eff["content_guard_layers"] == []


def test_reset_clears_guard(adm):
    assert _put(adm, _det()).status_code == 200
    r = adm.put("/admin/applications/g1/policy", json={"reset": ["content_guard"]})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["content_guard"] is None
    assert r.json()["effective"]["content_guard_mode"] == "off"


def test_monitor_requires_layers_422(adm):
    assert _reason(_put(adm, {"mode": "monitor"})) == "no_layers"
    assert _stored(adm) is None or _stored(adm)["content_guard"] is None


def test_duplicate_rule_id_422_and_nothing_stored(adm):
    assert _reason(_put(adm, _det(rules=(_RULE, _RULE)))) == "duplicate_rule_id"
    p = _stored(adm)
    assert p is None or p["content_guard"] is None


def test_regex_too_slow_422(adm):
    slow = {"id": "slow", "kind": "regex", "value": "(a+)+$", "category": "x"}
    assert _reason(_put(adm, _det(rules=(slow,)))) == "regex_too_slow"


def test_bad_regex_422(adm):
    bad = {"id": "bad", "kind": "regex", "value": "(", "category": "x"}
    _reason(_put(adm, _det(rules=(bad,))))


def test_unknown_classifier_model_422(adm):
    g = {"mode": "enforce", "classifier": {"model": "nope"}}
    assert _reason(_put(adm, g)) == "unknown_classifier_model"


def test_classifier_not_guard_role_422(adm):
    assert adm.post("/admin/infra/models", json=_CHAT_ROW).status_code == 200
    g = {"mode": "enforce", "classifier": {"model": "chat1"}}
    assert _reason(_put(adm, g)) == "classifier_not_guard_role"


def test_classifier_guard_role_accepted(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    g = {"mode": "enforce", "classifier": {"model": "lg"}}
    r = _put(adm, g)
    assert r.status_code == 200, r.text
    assert r.json()["effective"]["content_guard_layers"] == ["classifier"]


def test_unknown_judge_model_422(adm):
    g = {"mode": "enforce", "judge": {"model": "nope", "policy": "refuse x"}}
    assert _reason(_put(adm, g)) == "unknown_judge_model"


def test_judge_not_chat_role_422(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    g = {"mode": "enforce", "judge": {"model": "lg", "policy": "refuse x"}}
    assert _reason(_put(adm, g)) == "judge_not_chat_role"


def test_judge_not_allowed_for_app_422(adm):
    adm.post("/admin/applications", json={"id": "other", "name": "O"})
    row = {**_CHAT_ROW, "allowed_app_ids": ["other"]}
    assert adm.post("/admin/infra/models", json=row).status_code == 200
    g = {"mode": "enforce", "judge": {"model": "chat1", "policy": "refuse x"}}
    assert _reason(_put(adm, g)) == "judge_not_allowed_for_app"


def test_judge_chat_model_accepted(adm):
    assert adm.post("/admin/infra/models", json=_CHAT_ROW).status_code == 200
    g = {"mode": "enforce", "judge": {"model": "chat1", "policy": "refuse x"}}
    r = _put(adm, g)
    assert r.status_code == 200, r.text
    assert r.json()["effective"]["content_guard_layers"] == ["judge"]


def test_guard_change_bumps_app_policy_version(adm):
    a = _put(adm, _det()).json()["policy"]["content_guard"]
    other = {**_RULE, "value": "osprey"}
    b = _put(adm, _det(rules=(other,))).json()["policy"]["content_guard"]
    va = AppPolicyView(residency="any", content_guard=a).version()
    vb = AppPolicyView(residency="any", content_guard=b).version()
    assert va != vb != AppPolicyView(residency="any").version()


def test_onboard_guard_role_requires_protocol(adm):
    row = {k: v for k, v in _GUARD_ROW.items() if k != "guard_protocol"}
    r = adm.post("/admin/infra/models", json=row)
    assert r.status_code == 422 and "GUARD_PROTOCOL_REQUIRED" in r.text


def test_onboard_guard_protocol_unknown_422(adm):
    r = adm.post("/admin/infra/models", json={**_GUARD_ROW, "guard_protocol": "x"})
    assert r.status_code == 422 and "GUARD_PROTOCOL_UNKNOWN" in r.text


@pytest.mark.parametrize("role", ["chat", None])
def test_onboard_protocol_without_guard_role_422(adm, role):
    r = adm.post("/admin/infra/models", json={**_GUARD_ROW, "role": role})
    assert r.status_code == 422 and "GUARD_PROTOCOL_WITHOUT_ROLE" in r.text


def test_edit_validates_role_too(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    r = adm.put("/admin/infra/models/lg", json={**_GUARD_ROW, "role": "chat"})
    assert r.status_code == 422 and "GUARD_PROTOCOL_WITHOUT_ROLE" in r.text


def _put_model(c, slug, row):
    return c.put(f"/admin/infra/models/{slug}", json=row)


def test_put_omitting_role_keeps_guard_and_out_of_pool(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    row = {k: v for k, v in _GUARD_ROW.items() if k not in ("role", "guard_protocol")}
    assert _put_model(adm, "lg", {**row, "display_name": "renamed"}).status_code == 200
    m = next(m for m in adm.get("/admin/infra/models").json() if m["slug"] == "lg")
    assert (m["role"], m["guard_protocol"], m["display_name"]) == (
        "guard", "llama_guard", "renamed")
    reg = adm.app.state.registry
    assert "lg" not in {c.name for c in reg.effective_pool()}
    assert reg.guard_model("lg") is not None


def test_put_explicit_role_change_works(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    chat = {**_GUARD_ROW, "role": "chat", "guard_protocol": None}
    assert _put_model(adm, "lg", chat).status_code == 200
    m = next(m for m in adm.get("/admin/infra/models").json() if m["slug"] == "lg")
    assert (m["role"], m["guard_protocol"]) == ("chat", None)
    assert "lg" in {c.name for c in adm.app.state.registry.effective_pool()}


def test_put_role_chat_alone_on_guard_row_422(adm):
    # the stored protocol is kept, so chat + protocol is refused
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    row = {k: v for k, v in _GUARD_ROW.items() if k != "guard_protocol"}
    r = _put_model(adm, "lg", {**row, "role": "chat"})
    assert r.status_code == 422 and "GUARD_PROTOCOL_WITHOUT_ROLE" in r.text


def test_onboard_guard_listed_with_role(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    assert adm.post("/admin/infra/models", json=_CHAT_ROW).status_code == 200
    rows = {m["slug"]: m for m in adm.get("/admin/infra/models").json()}
    assert rows["lg"]["role"] == "guard"
    assert rows["lg"]["guard_protocol"] == "llama_guard"
    assert rows["chat1"]["role"] == "chat"
    assert rows["chat1"]["guard_protocol"] is None


def test_guard_probe_receives_protocol(adm, monkeypatch):
    seen = {}

    async def spy(endpoint, slug, env, **kw):
        seen.update(kw)
        return ProbeResult(True, "ok")
    monkeypatch.setattr("app.api.admin_routes.probe_endpoint", spy)
    row = {**_GUARD_ROW, "guard_protocol": "nemoguard_jailbreak_detect"}
    assert adm.post("/admin/infra/models", json=row).status_code == 200
    assert seen.get("guard_protocol") == "nemoguard_jailbreak_detect"


# --- lint warnings -------------------------------------------------------------

def test_onprem_only_app_cloud_judge_warns(adm):
    adm.post("/admin/applications", json={"id": "op", "name": "OP",
                                          "default_residency": "onprem_only"})
    g = {"mode": "enforce", "judge": {"model": "azure-gpt-mid", "policy": "refuse x"}}
    r = _put(adm, g, app="op")
    assert r.status_code == 200, r.text
    assert ("content guard model azure-gpt-mid is not permitted for this app's "
            "placement") in r.json()["warnings"]


def test_disabled_guard_model_warns(adm, monkeypatch):
    async def down(*a, **k):
        return ProbeResult(False, "boom")
    monkeypatch.setattr("app.api.admin_routes.probe_endpoint", down)
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    r = _put(adm, {"mode": "enforce", "classifier": {"model": "lg"}})
    assert r.status_code == 200, r.text
    assert "content guard model lg is disabled" in r.json()["warnings"]


def test_guard_warnings_silent_when_off_or_fine(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    r = _put(adm, {"mode": "enforce", "classifier": {"model": "lg"}})
    assert not [w for w in r.json()["warnings"] if w.startswith("content guard")]


_WARN = ("content guard classifier {slug} ({protocol}) reads the redacted request because "
         "model_input is redact; redaction can hide jailbreak cues (a persona name such as "
         "DAN becomes a placeholder), so pair it with deterministic rules for injection "
         "phrases (see docs/reference/content-guard.md, B144)")


def _onboard_guard(c, slug, protocol):
    row = {**_GUARD_ROW, "slug": slug, "guard_protocol": protocol}
    assert c.post("/admin/infra/models", json=row).status_code == 200


def _redaction_warnings(r):
    assert r.status_code == 200, r.text
    return [w for w in r.json()["warnings"] if "reads the redacted request" in w]


@pytest.mark.parametrize("mode", ["enforce", "monitor"])
def test_jailbreak_classifier_on_redacted_input_warns(adm, mode):
    _onboard_guard(adm, "jb", "nemoguard_jailbreak_detect")
    r = _put(adm, {"mode": mode, "classifier": {"model": "jb"}})
    assert _redaction_warnings(r) == [
        _WARN.format(slug="jb", protocol="nemoguard_jailbreak_detect")]


def test_sequence_classifier_on_redacted_input_warns(adm):
    _onboard_guard(adm, "sc", "sequence_classifier")
    r = _put(adm, {"mode": "enforce", "classifier": {"model": "sc"}})
    assert _redaction_warnings(r) == [_WARN.format(slug="sc", protocol="sequence_classifier")]


def test_prompt_only_classifier_with_raw_model_input_silent(adm):
    _onboard_guard(adm, "jb", "nemoguard_jailbreak_detect")
    # model_input is its own axis; onprem_only is not required for raw here.
    r = _put(adm, {"mode": "enforce", "classifier": {"model": "jb"}},
             model_input="raw", client_output="raw")
    assert _redaction_warnings(r) == []


def test_response_capable_classifier_on_redacted_input_silent(adm):
    _onboard_guard(adm, "cs", "nemoguard_content_safety")
    r = _put(adm, {"mode": "enforce", "classifier": {"model": "cs"}})
    assert _redaction_warnings(r) == []


def test_jailbreak_classifier_mode_off_silent(adm):
    _onboard_guard(adm, "jb", "nemoguard_jailbreak_detect")
    r = _put(adm, {"mode": "off", "classifier": {"model": "jb"}})
    assert _redaction_warnings(r) == []


# --- probe fallback --------------------------------------------------------------

def _mock_routes(monkeypatch, routes):
    import httpx
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(routes.get(request.url.path, 404), json={})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return seen


def test_jailbreak_probe_falls_back_to_health_ready(monkeypatch):
    from app.apps.probe import probe_endpoint
    seen = _mock_routes(monkeypatch, {"/v1/health/ready": 200})
    r = asyncio.run(probe_endpoint("http://jb", "jb", None,
                                   guard_protocol="nemoguard_jailbreak_detect"))
    assert r.ok and seen == ["/models", "/v1/health/ready"]


def test_other_protocols_do_not_fall_back(monkeypatch):
    from app.apps.probe import probe_endpoint
    seen = _mock_routes(monkeypatch, {"/v1/health/ready": 200})
    r = asyncio.run(probe_endpoint("http://jb", "jb", None,
                                   guard_protocol="llama_guard"))
    assert not r.ok and seen == ["/models"]


def test_jailbreak_probe_v1_base_does_not_double_v1(monkeypatch):
    from app.apps.probe import probe_endpoint
    seen = _mock_routes(monkeypatch, {"/v1/health/ready": 200})
    r = asyncio.run(probe_endpoint("http://jb/v1", "jb", None,
                                   guard_protocol="nemoguard_jailbreak_detect"))
    assert r.ok and seen == ["/v1/models", "/v1/health/ready"]


@pytest.mark.parametrize("status", [404, 500, 503])
def test_jailbreak_health_failure_leaves_probe_failed(monkeypatch, status):
    from app.apps.probe import probe_endpoint
    _mock_routes(monkeypatch, {"/v1/health/ready": status})
    r = asyncio.run(probe_endpoint("http://jb", "jb", None,
                                   guard_protocol="nemoguard_jailbreak_detect"))
    assert not r.ok and r.status == "unreachable"


# --- fix round 1 ---------------------------------------------------------------

def test_snapshot_excludes_guard_rows(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    assert adm.post("/admin/infra/models", json=_CHAT_ROW).status_code == 200
    slugs = {m["slug"] for m in adm.get("/admin/config-snapshot").json()["onboarded"]}
    assert "chat1" in slugs and "lg" not in slugs


def test_classifier_no_longer_resolving_warns(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    assert _put(adm, {"mode": "enforce", "classifier": {"model": "lg"}}).status_code == 200
    assert adm.delete("/admin/infra/models/lg").status_code == 200
    r = adm.put("/admin/applications/g1/policy", json={"max_rpm": 5})
    assert any(w.startswith("content guard classifier lg ") for w in r.json()["warnings"])


def test_judge_not_in_pool_warns(adm):
    assert adm.post("/admin/infra/models", json=_CHAT_ROW).status_code == 200
    g = {"mode": "enforce", "judge": {"model": "chat1", "policy": "refuse x"}}
    assert _put(adm, g).status_code == 200
    assert adm.delete("/admin/infra/models/chat1").status_code == 200
    r = adm.put("/admin/applications/g1/policy", json={"max_rpm": 5})
    assert any(w.startswith("content guard judge chat1 ") for w in r.json()["warnings"])


def test_refused_guard_write_leaves_policy_unchanged(adm):
    assert adm.put("/admin/applications/g1/policy",
                   json={"max_rpm": 7, "content_guard": _det()}).status_code == 200
    before = adm.get("/admin/applications/g1").text
    r = adm.put("/admin/applications/g1/policy",
                json={"max_rpm": 9, "content_guard": _det(rules=(_RULE, _RULE))})
    assert _reason(r) == "duplicate_rule_id"
    assert adm.get("/admin/applications/g1").text == before


_JB_ROW = {"slug": "jb", "display_name": "JB", "tier": "cheap", "role": "guard",
           "guard_protocol": "nemoguard_jailbreak_detect", "endpoint": "http://jb/v1",
           "price_input": 0.0, "price_output": 0.0}


def test_check_output_jailbreak_only_422(adm):
    assert adm.post("/admin/infra/models", json=_JB_ROW).status_code == 200
    g = {"mode": "enforce", "check_output": True, "classifier": {"model": "jb"}}
    assert _reason(_put(adm, g)) == "no_output_layers"


def test_check_output_jailbreak_plus_rule_ok(adm):
    assert adm.post("/admin/infra/models", json=_JB_ROW).status_code == 200
    g = {"mode": "enforce", "check_output": True, "classifier": {"model": "jb"},
         "deterministic": {"rules": [_RULE]}}
    assert _put(adm, g).status_code == 200


def test_check_output_response_capable_classifier_ok(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    g = {"mode": "enforce", "check_output": True, "classifier": {"model": "lg"}}
    assert _put(adm, g).status_code == 200


def test_check_output_rules_only_ok(adm):
    assert _put(adm, {**_det(), "check_output": True}).status_code == 200


def test_check_output_false_jailbreak_only_ok(adm):
    assert adm.post("/admin/infra/models", json=_JB_ROW).status_code == 200
    g = {"mode": "enforce", "check_output": False, "classifier": {"model": "jb"}}
    assert _put(adm, g).status_code == 200


def test_check_output_under_mode_off_is_inert_not_refused(adm):
    # Spec §3: check_output with mode off is legal and inert, even with no layers.
    assert adm.post("/admin/infra/models", json=_JB_ROW).status_code == 200
    g = {"mode": "off", "check_output": True, "classifier": {"model": "jb"}}
    assert _put(adm, g).status_code == 200


# --- B132: guard circuit in the console list --------------------------------

def _row(c, slug):
    return next(m for m in c.get("/admin/infra/models").json() if m["slug"] == slug)


def _trip(breaker, slug, n=3):
    for _ in range(n):
        breaker.record_failure(slug)


def test_list_guard_row_shows_guard_circuit(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    _trip(adm.app.state.content_guard._breaker, "lg")
    assert adm.app.state.breaker.state("lg").state == "closed"
    row = _row(adm, "lg")
    assert row["circuit"]["state"] == "open"
    assert row["circuit"]["open_until_s"] > 0
    assert row["circuit_scope"] == "guard"


def test_list_guard_row_ignores_routing_circuit(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    _trip(adm.app.state.breaker, "lg")
    assert adm.app.state.breaker.state("lg").state == "open"
    row = _row(adm, "lg")
    assert row["circuit"]["state"] == "closed"
    assert row["circuit_scope"] == "guard"


def test_list_chat_row_keeps_routing_circuit(adm):
    assert adm.post("/admin/infra/models", json=_CHAT_ROW).status_code == 200
    _trip(adm.app.state.content_guard._breaker, "chat1")   # judge-style: guard circuit not shown
    row = _row(adm, "chat1")
    assert row["circuit"]["state"] == "closed"
    assert row["circuit_scope"] == "routing"
    _trip(adm.app.state.breaker, "chat1")
    row = _row(adm, "chat1")
    assert row["circuit"]["state"] == "open"
    assert row["circuit_scope"] == "routing"


def test_list_guard_row_without_content_guard_reads_closed(adm):
    assert adm.post("/admin/infra/models", json=_GUARD_ROW).status_code == 200
    adm.app.state.content_guard = None
    row = _row(adm, "lg")
    assert row["circuit"] == {"state": "closed", "consecutive_failures": 0,
                              "open_until_s": None}
    assert row["circuit_scope"] == "guard"
