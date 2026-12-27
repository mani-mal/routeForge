"""Admin API: auth gating, app/token lifecycle, policy, usage (Phase 3)."""
import pytest
from fastapi.testclient import TestClient

from app.main import create_app

_ADMIN = {"email": "admin@routeforge.local", "password": "changeme"}
_MSG = {"messages": [{"role": "user", "content": "hi"}]}


def _login(client):
    r = client.post("/admin/login", json=_ADMIN)
    assert r.status_code == 200
    return r


def test_admin_routes_require_login(client):
    assert client.get("/admin/applications").status_code == 401
    assert client.get("/admin/me").status_code == 401


def test_bad_credentials_rejected(client):
    r = client.post("/admin/login", json={"email": _ADMIN["email"], "password": "nope"})
    assert r.status_code == 401


def test_login_then_list_seeded_apps(client):
    _login(client)
    r = client.get("/admin/applications")
    assert r.status_code == 200
    ids = {a["id"] for a in r.json()}
    assert {"acme", "hospital", "default"} <= ids


def test_create_application_issues_a_working_token(client):
    _login(client)
    r = client.post("/admin/applications", json={"id": "newapp", "name": "New App"})
    assert r.status_code == 200
    token = r.json()["token"]
    assert token.startswith("rf_live_")
    # end-to-end proof: the freshly issued token authenticates a real request
    served = client.post("/v1/chat/completions",
                         headers={"Authorization": f"Bearer {token}"}, json=_MSG)
    assert served.status_code == 200


def test_duplicate_application_id_conflicts(client):
    _login(client)
    assert client.post("/admin/applications",
                       json={"id": "dup", "name": "A"}).status_code == 200
    assert client.post("/admin/applications",
                       json={"id": "dup", "name": "B"}).status_code == 409


def test_policy_then_rate_limit_enforced(client):
    _login(client)
    token = client.post("/admin/applications",
                        json={"id": "limited", "name": "Ltd"}).json()["token"]
    assert client.put("/admin/applications/limited/policy",
                      json={"max_rpm": 1}).status_code == 200
    h = {"Authorization": f"Bearer {token}"}
    assert client.post("/v1/chat/completions", headers=h, json=_MSG).status_code == 200
    assert client.post("/v1/chat/completions", headers=h, json=_MSG).status_code == 429


def test_token_revocation_blocks_serving(client):
    _login(client)
    client.post("/admin/applications", json={"id": "revapp", "name": "Rev"})
    made = client.post("/admin/applications/revapp/tokens", json={"name": "t2"}).json()
    h = {"Authorization": f"Bearer {made['token']}"}
    assert client.post("/v1/chat/completions", headers=h, json=_MSG).status_code == 200
    assert client.post(f"/admin/tokens/{made['id']}/revoke").json()["ok"] is True
    assert client.post("/v1/chat/completions", headers=h, json=_MSG).status_code == 401


def test_policy_full_capture_rejected_for_ineligible_app(client):
    _login(client)
    client.post("/admin/applications", json={"id": "onp", "name": "Onp",
                                             "default_residency": "onprem_only"})
    r = client.put("/admin/applications/onp/policy", json={"capture_io": "full"})
    assert r.status_code == 422
    assert "residency" in r.text.lower() or "project" in r.text.lower()
    # redacted is always allowed
    assert client.put("/admin/applications/onp/policy",
                      json={"capture_io": "redacted"}).status_code == 200


def test_policy_rejects_bad_residency(client):
    _login(client)
    client.post("/admin/applications", json={"id": "resapp", "name": "Res"})
    r = client.put("/admin/applications/resapp/policy", json={"residency": "bogus"})
    assert r.status_code == 422
    assert "residency" in r.text.lower()
    # a valid residency is accepted
    assert client.put("/admin/applications/resapp/policy",
                      json={"residency": "private_cloud_ok"}).status_code == 200


def test_usage_summary_reflects_served_requests(client):
    _login(client)
    token = client.post("/admin/applications",
                        json={"id": "u1", "name": "U1"}).json()["token"]
    client.post("/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"}, json=_MSG)
    r = client.get("/admin/usage", params={"application_id": "u1"})
    assert r.status_code == 200
    body = r.json()
    assert body["count"] >= 1
    assert body["total_tokens"] > 0


def test_manual_langfuse_creds_enable_full_capture(client):
    _login(client)
    resp = client.post("/admin/applications",
                       json={"id": "airgap", "name": "Airgap"}).json()
    app_id = resp["application"]["id"]
    # Before creds: full is rejected (no own project) — Phase B lint.
    r = client.put(f"/admin/applications/{app_id}/policy", json={"capture_io": "full"})
    assert r.status_code == 422
    # Attach manual creds.
    r = client.put(f"/admin/applications/{app_id}/langfuse?verify=false", json={
        "host": "http://airgap:3000", "public_key": "pk", "secret_key": "sk",
        "project_id": "proj_air"})
    assert r.status_code == 200, r.text
    # Now full is permitted for an app that declares the no-protection
    # posture (B31: required at every residency).
    r = client.put(f"/admin/applications/{app_id}/policy",
                   json={"capture_io": "full", "policy_mode": "passthrough"})
    assert r.status_code == 200, r.text


def test_manual_langfuse_creds_404_for_unknown_app(client):
    _login(client)
    r = client.put("/admin/applications/doesnotexist/langfuse?verify=false", json={
        "host": "http://h:3000", "public_key": "pk", "secret_key": "sk",
        "project_id": "p"})
    assert r.status_code == 404


def test_manual_langfuse_creds_requires_admin_login(client):
    r = client.put("/admin/applications/anything/langfuse?verify=false", json={
        "host": "http://h:3000", "public_key": "pk", "secret_key": "sk",
        "project_id": "p"})
    assert r.status_code == 401


def test_app_dict_never_returns_secret(client):
    _login(client)
    resp = client.post("/admin/applications",
                       json={"id": "nosecret", "name": "NoSecret"}).json()
    app_id = resp["application"]["id"]
    client.put(f"/admin/applications/{app_id}/langfuse?verify=false", json={
        "host": "http://h:3000", "public_key": "pk", "secret_key": "TOPSECRET",
        "project_id": "p"})
    body = client.get("/admin/applications").json()
    blob = str(body)
    assert "TOPSECRET" not in blob
    app = next(a for a in body if a["id"] == app_id)
    assert app["has_langfuse_keys"] is True
    assert app["langfuse_host"] == "http://h:3000"


def test_manual_langfuse_creds_rejects_blank_or_bad_input(client):
    _login(client)
    resp = client.post("/admin/applications",
                       json={"id": "badcreds", "name": "BadCreds"}).json()
    app_id = resp["application"]["id"]
    # Blank/whitespace-only secret_key must not silently encrypt to a
    # non-empty Fernet token and unlock capture_io='full'.
    r = client.put(f"/admin/applications/{app_id}/langfuse?verify=false", json={
        "host": "https://h:3000", "public_key": "pk", "secret_key": "   ",
        "project_id": "p"})
    assert r.status_code == 422
    # Non-http(s) host is rejected too.
    r = client.put(f"/admin/applications/{app_id}/langfuse?verify=false", json={
        "host": "not-a-url", "public_key": "pk", "secret_key": "sk",
        "project_id": "p"})
    assert r.status_code == 422
    # Neither rejected call actually stored creds.
    body = client.get("/admin/applications").json()
    app = next(a for a in body if a["id"] == app_id)
    assert app["has_langfuse_keys"] is False


def test_policy_pii_detection_downgrade_ok_when_any_residency_and_capture_off(client):
    # (a) valid downgrade on an `any`-residency app with capture explicitly off.
    _login(client)
    client.post("/admin/applications", json={"id": "pii-ok", "name": "PiiOk"})
    r = client.put("/admin/applications/pii-ok/policy",
                   json={"pii_detection": "regex", "capture_io": "off"})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["pii_detection"] == "regex"


def test_policy_pii_detection_downgrade_allowed_for_onprem_only_with_capture_off(client):
    # (b) pii_detection="off" on an onprem_only app is ALLOWED, provided no
    # telemetry I/O is captured. Residency and detection are independent axes:
    # the onprem_only floor comes from `app_policy.residency` in context.py and
    # never consults pii_detection, so refusing this protected nothing while
    # pushing operators toward the strictly-less-safe `residency: "any"` +
    # allowed_providers pin. On-prem is the SAFEST place to run the gate open —
    # the model is inside the customer's boundary. capture_io defaults to "off"
    # globally (config/serving.yaml), so this write needs no capture_io at all.
    _login(client)
    client.post("/admin/applications", json={"id": "pii-onprem", "name": "PiiOnprem",
                                              "default_residency": "onprem_only"})
    # Residency sent explicitly so the clamp is judged on a stated onprem_only,
    # not only on the application's default (which the policy row leaves null).
    r = client.put("/admin/applications/pii-onprem/policy",
                   json={"pii_detection": "off", "residency": "onprem_only"})
    assert r.status_code == 200, r.text
    got = client.get("/admin/applications/pii-onprem").json()
    assert got["policy"]["pii_detection"] == "off"
    # The residency floor is untouched by the downgrade — this is the whole
    # point: unredacted prompts WITHOUT giving up rule 3.
    assert got["policy"]["residency"] == "onprem_only"


def test_policy_pii_downgrade_rejected_for_onprem_only_with_capture_redacted(client):
    # (b2) the envelope: an onprem_only app running detection off may not
    # capture "redacted" telemetry — there is no detector to redact with — so
    # it stays a 422. For an onprem_only app detection off is NOT a declared
    # no-protection posture (only raw/raw is), so the message must not offer
    # 'full' as an alternative.
    _login(client)
    client.post("/admin/applications", json={"id": "pii-onprem-cap",
                                             "name": "PiiOnpremCap",
                                             "default_residency": "onprem_only"})
    r = client.put("/admin/applications/pii-onprem-cap/policy",
                   json={"pii_detection": "off", "capture_io": "redacted"})
    assert r.status_code == 422
    assert "capture_io" in r.text.lower()
    assert "full" not in r.text.lower()


def test_redacted_refusal_does_not_offer_full_without_a_declared_posture(client):
    # The other half of `_capture_alternatives`: detection off only because the
    # app sent no detector of its own is not a declaration by the app, so
    # 'full' is not offered. Reached here through passthrough + an explicit
    # model_input=redact (preset detection off counts as declared -> offered).
    _login(client)
    client.post("/admin/applications", json={"id": "cap-alt", "name": "CapAlt"})
    r = client.put("/admin/applications/cap-alt/policy",
                   json={"policy_mode": "passthrough", "capture_io": "redacted"})
    assert r.status_code == 422
    assert "capture_io='full'" in r.text


def test_policy_pii_detection_downgrade_rejected_when_capture_enabled(client):
    # (c) pii_detection="off" while capture_io="redacted" is in effect -> 422.
    _login(client)
    client.post("/admin/applications", json={"id": "pii-captured", "name": "PiiCaptured"})
    assert client.put("/admin/applications/pii-captured/policy",
                      json={"capture_io": "redacted"}).status_code == 200
    r = client.put("/admin/applications/pii-captured/policy", json={"pii_detection": "off"})
    assert r.status_code == 422
    assert "capture_io" in r.text.lower()


def test_policy_regex_downgrade_accepted_with_capture_redacted(client):
    # Task 3: the over-strict validator used to reject `pii_detection=regex`
    # combined with `capture_io=redacted`, claiming the sanitized prompt "is
    # raw". Under `regex` the gate's RegexDetector DOES redact (SSN/card/
    # email/custom recognizers), so the sanitized prompt is not raw --
    # `regex` + `redacted` must be accepted (with the deployment's default
    # `allow_app_pii_downgrade=true`, as the other regex tests above arrange).
    _login(client)
    client.post("/admin/applications", json={"id": "regex-redacted", "name": "RegexRedacted"})
    r = client.put("/admin/applications/regex-redacted/policy",
                   json={"pii_detection": "regex", "capture_io": "redacted"})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["pii_detection"] == "regex"
    assert r.json()["policy"]["capture_io"] == "redacted"
    got = client.get("/admin/applications/regex-redacted").json()
    assert got["policy"]["pii_detection"] == "regex"
    assert got["policy"]["capture_io"] == "redacted"


def test_policy_off_downgrade_still_rejected_with_capture_redacted(client):
    # Counterpart to the test above: only `off` -- not `regex` -- leaves the
    # "sanitized" prompt actually raw, so only `off` + `redacted` stays a 422.
    # The message must name `off`, not the old blanket `off/regex` wording.
    _login(client)
    client.post("/admin/applications", json={"id": "off-redacted", "name": "OffRedacted"})
    r = client.put("/admin/applications/off-redacted/policy",
                   json={"pii_detection": "off", "capture_io": "redacted"})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert "cannot be combined with pii_detection off" in detail
    assert "off/regex" not in detail.lower()


def test_policy_stream_unverified_rejected_for_onprem_only(client):
    # (d) stream_mode="stream_unverified" on an onprem_only app -> 422.
    _login(client)
    client.post("/admin/applications", json={"id": "stream-onprem", "name": "StreamOnprem",
                                              "default_residency": "onprem_only"})
    r = client.put("/admin/applications/stream-onprem/policy",
                   json={"stream_mode": "stream_unverified"})
    assert r.status_code == 422
    assert "onprem_only" in r.text.lower()


def test_policy_effective_stream_mode_reevaluates_on_residency_only_put(client):
    # Fix round 2: the stream_unverified clamp must key on the EFFECTIVE
    # post-write stream_mode (body value, else stored), not on
    # body.stream_mode alone. Otherwise a stored stream_unverified app can be
    # flipped to onprem_only via a PUT that never mentions stream_mode,
    # silently skipping the clamp entirely.
    _login(client)
    client.post("/admin/applications", json={"id": "eff-stream-onprem", "name": "EffStreamOnprem"})
    assert client.put("/admin/applications/eff-stream-onprem/policy",
                      json={"stream_mode": "stream_unverified"}).status_code == 200
    r = client.put("/admin/applications/eff-stream-onprem/policy",
                   json={"residency": "onprem_only"})
    assert r.status_code == 422, r.text
    assert "stream_unverified" in r.text.lower()
    got = client.get("/admin/applications/eff-stream-onprem").json()
    assert got["policy"]["residency"] != "onprem_only"


def test_policy_rejects_bad_enum_values(client):
    # (e) values outside the canonical enums -> 422.
    _login(client)
    client.post("/admin/applications", json={"id": "bad-enum", "name": "BadEnum"})
    r = client.put("/admin/applications/bad-enum/policy",
                   json={"pii_detection": "bogus"})
    assert r.status_code == 422
    r = client.put("/admin/applications/bad-enum/policy",
                   json={"stream_mode": "bogus"})
    assert r.status_code == 422


def test_policy_deployment_ceiling_blocks_pii_downgrade(monkeypatch):
    # (f) allow_app_pii_downgrade: false blocks a downgrade even when residency
    # and capture_io would otherwise permit it.
    monkeypatch.setenv("SP_ALLOW_APP_PII_DOWNGRADE", "false")
    with TestClient(create_app()) as c:
        _login(c)
        c.post("/admin/applications", json={"id": "pii-locked", "name": "PiiLocked"})
        r = c.put("/admin/applications/pii-locked/policy",
                  json={"pii_detection": "regex", "capture_io": "off"})
        assert r.status_code == 422
        assert "disabled" in r.text.lower()


def test_policy_pii_downgrade_ceiling_covers_the_passthrough_preset(monkeypatch):
    """Task 9 review round 1 (Fix round 1): `allow_app_pii_downgrade: false`
    must reassign detection back to the deployment default for the
    PASSTHROUGH PRESET too, not just an explicit per-app `pii_detection`
    override (app/policy/compile.py's ceiling clamp, ~line 309, keys on the
    resolved value being off/regex, not on its SOURCE). Concrete regression
    for the drift the old `ui/src/admin/AppSettings.tsx::effDetectionFor`
    client-side mirror had: it only covered the app-value and preset rungs,
    so it computed "off" here and blocked Save with a 4xx the server never
    intended. `capture_io: redacted` must be ACCEPTED, and the admin
    response's `effective.detection` -- what the UI now reads instead of
    re-deriving -- must report the deployment default, never "off"."""
    monkeypatch.setenv("SP_ALLOW_APP_PII_DOWNGRADE", "false")
    with TestClient(create_app()) as c:
        _login(c)
        c.post("/admin/applications", json={"id": "ceiling-passthrough", "name": "X"})
        r = c.put("/admin/applications/ceiling-passthrough/policy",
                  json={"policy_mode": "passthrough", "capture_io": "redacted"})
        assert r.status_code == 200, r.text
        assert r.json()["effective"]["detection"] != "off"
        assert r.json()["policy"]["capture_io"] == "redacted"
        # GET must report the SAME compiled value as the PUT response.
        got = c.get("/admin/applications/ceiling-passthrough")
        assert got.json()["effective"]["detection"] == r.json()["effective"]["detection"]


def test_admin_app_carries_the_effective_block(client):
    """The admin GET/PUT response's `effective` block (Task 9 Fix round 1) is
    the compiled EffectivePolicy's axis values -- what the console reads
    instead of re-deriving `compile_policy`'s precedence."""
    _login(client)
    client.post("/admin/applications", json={"id": "eff-block", "name": "X"})
    r = client.get("/admin/applications/eff-block")
    assert r.status_code == 200
    eff = r.json()["effective"]
    assert set(eff) == {"model_input", "client_output", "telemetry_io",
                        "detection", "content_integrity",
                        "allowed_regions", "require_no_retention",
                        "tool_args_min_score",
                        # B122: the risk-floor bar and its deployment ceiling.
                        "risk_min_score", "max_risk_min_score",
                        # B108: the effective (ceiling-capped) advisor mode.
                        "adaptive_routing", "adaptive_routing_sample_rate",
                        # B81 step 2a: the effective (ceiling-capped) effort mode.
                        "reasoning_effort_routing", "reasoning_effort_sample_rate",
                        "content_guard_mode", "content_guard_layers",
                        # B131/B133
                        "content_guard_source", "content_guard_preset",
                        "content_guard_required", "content_guard_category_actions"}
    # Default app (no policy row, enforced): both data-handling axes redact.
    assert eff["model_input"] == "redact"
    assert eff["client_output"] == "redact"
    # P1b requirements default to no constraint (design doc §3).
    assert eff["allowed_regions"] is None
    assert eff["require_no_retention"] is False


def test_policy_pii_and_stream_mode_round_trip(client):
    # (g) GET after PUT reflects the persisted values.
    _login(client)
    client.post("/admin/applications", json={"id": "roundtrip", "name": "Roundtrip"})
    r = client.put("/admin/applications/roundtrip/policy",
                   json={"pii_detection": "presidio",
                         "stream_mode": "verified_then_stream"})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["pii_detection"] == "presidio"
    assert r.json()["policy"]["stream_mode"] == "verified_then_stream"
    got = client.get("/admin/applications/roundtrip").json()
    assert got["policy"]["pii_detection"] == "presidio"
    assert got["policy"]["stream_mode"] == "verified_then_stream"


def test_policy_put_merges_not_replaces_capture_io(client):
    # Task 9 Part A regression: PUT full-replace semantics used to wipe
    # omitted fields to None. A partial PUT that only sets pii_detection
    # must NOT blank out the previously-stored capture_io.
    _login(client)
    client.post("/admin/applications", json={"id": "merge-capture", "name": "MergeCapture"})
    assert client.put("/admin/applications/merge-capture/policy",
                      json={"capture_io": "off"}).status_code == 200
    r = client.put("/admin/applications/merge-capture/policy",
                   json={"pii_detection": "off"})
    assert r.status_code == 200, r.text
    got = client.get("/admin/applications/merge-capture").json()
    assert got["policy"]["capture_io"] == "off"
    assert got["policy"]["pii_detection"] == "off"


def test_policy_put_merge_does_not_reset_residency(client):
    # Task 9 Part A: the "residency-reset footgun" — a partial PUT that
    # doesn't mention residency must not blank a previously-stored
    # onprem_only residency back to the app default.
    _login(client)
    client.post("/admin/applications", json={"id": "merge-residency", "name": "MergeRes"})
    assert client.put("/admin/applications/merge-residency/policy",
                      json={"residency": "onprem_only"}).status_code == 200
    r = client.put("/admin/applications/merge-residency/policy", json={"max_rpm": 20})
    assert r.status_code == 200, r.text
    got = client.get("/admin/applications/merge-residency").json()
    assert got["policy"]["residency"] == "onprem_only"
    assert got["policy"]["max_rpm"] == 20


def test_policy_raw_capture_allowed_for_non_onprem_app_with_own_langfuse(client):
    # Task 9 Part B: the new capability — pii_detection=off + capture_io=full
    # is allowed for a non-onprem app with its own provisioned Langfuse
    # project (operator flag on by default).
    _login(client)
    client.post("/admin/applications", json={"id": "raw-eval", "name": "RawEval"})
    r = client.put("/admin/applications/raw-eval/langfuse?verify=false", json={
        "host": "https://raw-eval-langfuse:3000", "public_key": "pk",
        "secret_key": "sk", "project_id": "proj_raw_eval"})
    assert r.status_code == 200, r.text
    r = client.put("/admin/applications/raw-eval/policy",
                   json={"pii_detection": "off", "capture_io": "full"})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["pii_detection"] == "off"
    assert r.json()["policy"]["capture_io"] == "full"
    got = client.get("/admin/applications/raw-eval").json()
    assert got["policy"]["pii_detection"] == "off"
    assert got["policy"]["capture_io"] == "full"


def _own_project_app(client, app_id: str) -> None:
    client.post("/admin/applications", json={"id": app_id, "name": app_id})
    r = client.put(f"/admin/applications/{app_id}/langfuse?verify=false", json={
        "host": f"https://{app_id}-langfuse:3000", "public_key": "pk",
        "secret_key": "sk", "project_id": f"proj_{app_id}"})
    assert r.status_code == 200, r.text


def test_b31_full_capture_refused_for_enforced_non_onprem_app(client):
    # B31: raw capture needs a declared no-protection posture at ANY residency,
    # not only onprem_only. Own project present, so it is the posture -- not
    # the project -- that refuses this.
    _login(client)
    _own_project_app(client, "b31-enforced")
    r = client.put("/admin/applications/b31-enforced/policy",
                   json={"residency": "any", "policy_mode": "enforced",
                         "pii_detection": "presidio", "capture_io": "full"})
    assert r.status_code == 422, r.text
    assert "no-protection posture" in r.text
    got = client.get("/admin/applications/b31-enforced").json()
    assert (got["policy"] or {}).get("capture_io") is None    # nothing persisted


def test_b31_full_capture_allowed_for_passthrough_non_onprem_app(client):
    _login(client)
    _own_project_app(client, "b31-pt")
    r = client.put("/admin/applications/b31-pt/policy",
                   json={"residency": "any", "policy_mode": "passthrough",
                         "capture_io": "full"})
    assert r.status_code == 200, r.text
    assert r.json()["effective"]["telemetry_io"] == "full"


def test_b31_full_capture_allowed_for_pii_off_non_onprem_app(client):
    _login(client)
    _own_project_app(client, "b31-piioff")
    r = client.put("/admin/applications/b31-piioff/policy",
                   json={"residency": "private_cloud_ok", "pii_detection": "off",
                         "capture_io": "full"})
    assert r.status_code == 200, r.text
    assert r.json()["effective"]["telemetry_io"] == "full"


def test_b31_onprem_pii_off_full_is_still_refused(client):
    # B31 only tightens: for onprem_only, pii_detection=off is not a declared
    # no-protection posture (residency beats eval; custom recognizers can
    # still redact model input). Own project present, so the posture refuses.
    _login(client)
    _own_project_app(client, "b31-onprem-piioff")
    r = client.put("/admin/applications/b31-onprem-piioff/policy",
                   json={"residency": "onprem_only", "pii_detection": "off",
                         "capture_io": "full"})
    assert r.status_code == 422, r.text
    assert "onprem_only" in r.text
    assert "pii_detection='off' alone does not qualify" in r.text
    # ...and raw/raw (passthrough) still does.
    r = client.put("/admin/applications/b31-onprem-piioff/policy",
                   json={"residency": "onprem_only", "policy_mode": "passthrough",
                         "capture_io": "full"})
    assert r.status_code == 200, r.text


def test_b31_default_residency_patch_cannot_strand_pii_off_full_on_onprem(client):
    # B31 review: a policy with no residency of its own inherits the app's
    # `default_residency`. Off-prem, pii_detection=off + capture_io=full is a
    # legal posture; moving the default to onprem_only through the APP PATCH
    # (not the policy PUT) must be judged the same way and refused.
    _login(client)
    _own_project_app(client, "b31-defres")
    r = client.put("/admin/applications/b31-defres/policy",
                   json={"pii_detection": "off", "capture_io": "full"})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["residency"] is None          # inherits the default
    r = client.patch("/admin/applications/b31-defres",
                     json={"default_residency": "onprem_only"})
    assert r.status_code == 422, r.text
    assert "onprem_only" in r.text
    got = client.get("/admin/applications/b31-defres").json()
    assert got["default_residency"] != "onprem_only"          # nothing applied
    # An unrelated PATCH (rename) is not blocked...
    r = client.patch("/admin/applications/b31-defres", json={"name": "Renamed"})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Renamed"
    # ...nor is a default_residency change whose result is legal.
    r = client.patch("/admin/applications/b31-defres",
                     json={"default_residency": "private_cloud_ok"})
    assert r.status_code == 200, r.text
    # And a policy that pins its own residency is not moved by the default.
    assert client.put("/admin/applications/b31-defres/policy",
                      json={"residency": "any"}).status_code == 200
    r = client.patch("/admin/applications/b31-defres",
                     json={"default_residency": "onprem_only"})
    assert r.status_code == 200, r.text


def test_policy_raw_capture_still_blocked_cases(client, monkeypatch):
    # Task 9 Part B: raw capture (pii off + capture full) stays blocked for:
    # onprem_only, no own Langfuse, capture_io=redacted, and operator flag off.
    _login(client)

    # onprem_only + full -> 422, with the detector on AND with
    # pii_detection=off: for onprem_only only model_input=raw AND
    # client_output=raw is a declared posture (unchanged by B31, which only
    # tightened the non-onprem side). See also
    # test_b31_onprem_pii_off_full_is_still_refused.
    client.post("/admin/applications", json={"id": "raw-onp", "name": "RawOnp",
                                              "default_residency": "onprem_only"})
    client.put("/admin/applications/raw-onp/langfuse?verify=false", json={
        "host": "https://raw-onp-langfuse:3000", "public_key": "pk",
        "secret_key": "sk", "project_id": "proj_raw_onp"})
    r = client.put("/admin/applications/raw-onp/policy", json={"capture_io": "full"})
    assert r.status_code == 422
    r = client.put("/admin/applications/raw-onp/policy",
                   json={"pii_detection": "off", "capture_io": "full"})
    assert r.status_code == 422

    # full + no own Langfuse -> 422
    client.post("/admin/applications", json={"id": "raw-nolf", "name": "RawNoLf"})
    r = client.put("/admin/applications/raw-nolf/policy",
                   json={"pii_detection": "off", "capture_io": "full"})
    assert r.status_code == 422

    # off + redacted -> 422 (sanitized-prompt seam)
    client.post("/admin/applications", json={"id": "raw-redacted", "name": "RawRedacted"})
    r = client.put("/admin/applications/raw-redacted/policy",
                   json={"pii_detection": "off", "capture_io": "redacted"})
    assert r.status_code == 422
    assert "capture_io" in r.text.lower()

    # operator flag off -> 422 even with own Langfuse + non-onprem
    monkeypatch.setenv("SP_ALLOW_APP_PII_DOWNGRADE", "false")
    with TestClient(create_app()) as c2:
        _login(c2)
        c2.post("/admin/applications", json={"id": "raw-flagoff", "name": "RawFlagOff"})
        c2.put("/admin/applications/raw-flagoff/langfuse?verify=false", json={
            "host": "https://raw-flagoff-langfuse:3000", "public_key": "pk",
            "secret_key": "sk", "project_id": "proj_raw_flagoff"})
        r = c2.put("/admin/applications/raw-flagoff/policy",
                   json={"pii_detection": "off", "capture_io": "full"})
        assert r.status_code == 422
        assert "disabled" in r.text.lower()


def test_policy_effective_capture_full_bypass_closed(client):
    # Task 9 Part B "effective-value bypass": once an app is legitimately at
    # capture_io=full with its own Langfuse project, a LATER partial PUT that
    # only sets pii_detection (capture_io omitted) must be judged on the
    # EFFECTIVE (still-full) capture_io, not treated as unset.
    _login(client)
    client.post("/admin/applications", json={"id": "eff-full", "name": "EffFull"})
    client.put("/admin/applications/eff-full/langfuse?verify=false", json={
        "host": "https://eff-full-langfuse:3000", "public_key": "pk",
        "secret_key": "sk", "project_id": "proj_eff_full"})
    assert client.put("/admin/applications/eff-full/policy",
                      json={"capture_io": "full",
                            "policy_mode": "passthrough"}).status_code == 200
    r = client.put("/admin/applications/eff-full/policy", json={"pii_detection": "off"})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["capture_io"] == "full"
    assert r.json()["policy"]["pii_detection"] == "off"


def test_policy_effective_capture_full_bypass_closed_without_own_langfuse(client):
    # Same effective-value clamp, but for an app that reached a STORED
    # capture_io='full' row without a Langfuse project attached (e.g. direct
    # DB state, out-of-band of this API's own clamp) — the effective-value
    # capture_io='full' clamp must re-check has-own-Langfuse on every write,
    # not trust the previously stored 'full', so a later partial PUT that
    # only sets pii_detection is still blocked.
    import asyncio
    from app.apps import store as _store

    _login(client)
    client.post("/admin/applications", json={"id": "eff-nolf", "name": "EffNoLf"})

    async def _seed_full_without_langfuse():
        async with client.app.state.db.session() as s:
            await _store.upsert_policy(s, "eff-nolf", capture_io="full")
            await s.commit()

    asyncio.run(_seed_full_without_langfuse())

    r = client.put("/admin/applications/eff-nolf/policy", json={"pii_detection": "off"})
    assert r.status_code == 422


def test_policy_effective_pii_reevaluates_on_capture_only_put(client):
    # Fix round 1: the pii-downgrade/redacted-seam clamp must key on the
    # EFFECTIVE post-write pii_detection (body value, else stored, else
    # global default), not on body.pii_detection alone. Otherwise a stored
    # pii=off app can be pushed to capture_io="redacted" via a PUT that
    # never mentions pii_detection at all, since the whole downgrade branch
    # would be skipped -> raw PII in "redacted" telemetry with no opt-in.
    _login(client)
    client.post("/admin/applications", json={"id": "eff-pii-redact", "name": "EffPiiRedact"})
    assert client.put("/admin/applications/eff-pii-redact/policy",
                      json={"pii_detection": "off", "capture_io": "off"}).status_code == 200
    r = client.put("/admin/applications/eff-pii-redact/policy",
                   json={"capture_io": "redacted"})
    assert r.status_code == 422, r.text
    assert "capture_io" in r.text.lower()
    # confirm nothing was persisted from the rejected write
    got = client.get("/admin/applications/eff-pii-redact").json()
    assert got["policy"]["capture_io"] == "off"


def test_policy_effective_capture_reevaluates_on_pii_only_put(client):
    # The effective-value guard: a stored pii=off + capture=full app is judged
    # on its stored 'full' by writes that never mention capture_io. Flipping
    # it to onprem_only is refused (pii off is not a posture there), and so
    # is turning its detector back on (that removes the posture anywhere).
    _login(client)
    client.post("/admin/applications", json={"id": "eff-pii-onprem", "name": "EffPiiOnprem"})
    assert client.put("/admin/applications/eff-pii-onprem/langfuse?verify=false", json={
        "host": "https://eff-pii-langfuse:3000", "public_key": "pk",
        "secret_key": "sk", "project_id": "proj_eff_pii"}).status_code == 200
    assert client.put("/admin/applications/eff-pii-onprem/policy",
                      json={"pii_detection": "off", "capture_io": "full"}).status_code == 200
    r = client.put("/admin/applications/eff-pii-onprem/policy",
                   json={"residency": "onprem_only"})
    assert r.status_code == 422, r.text
    assert "onprem_only" in r.text
    r = client.put("/admin/applications/eff-pii-onprem/policy",
                   json={"pii_detection": "presidio"})
    assert r.status_code == 422, r.text
    assert "no-protection posture" in r.text
    got = client.get("/admin/applications/eff-pii-onprem").json()
    assert got["policy"]["pii_detection"] == "off"


def test_policy_pii_downgrade_can_tighten_residency_when_capture_off(client):
    # The counterpart: a pii=off app with capture_io='off' may be tightened to
    # onprem_only. Nothing about that write weakens anything — it strictly
    # narrows routing while the telemetry envelope stays shut — and blocking it
    # was what drove operators to leave residency at "any" (the reported bug).
    _login(client)
    client.post("/admin/applications", json={"id": "eff-pii-tighten",
                                             "name": "EffPiiTighten"})
    assert client.put("/admin/applications/eff-pii-tighten/policy",
                      json={"pii_detection": "off", "capture_io": "off"}).status_code == 200
    r = client.put("/admin/applications/eff-pii-tighten/policy",
                   json={"residency": "onprem_only"})
    assert r.status_code == 200, r.text
    got = client.get("/admin/applications/eff-pii-tighten").json()
    assert got["policy"]["residency"] == "onprem_only"
    assert got["policy"]["pii_detection"] == "off"
    assert got["policy"]["capture_io"] == "off"


def test_policy_effective_pii_can_be_lifted_back_out(client):
    # Sanity check: the effective-value re-evaluation must not create a hard
    # trap. An app stored at pii_detection=off can always be lifted back to
    # presidio explicitly, even while capture_io is (or becomes) redacted.
    _login(client)
    client.post("/admin/applications", json={"id": "eff-pii-lift", "name": "EffPiiLift"})
    assert client.put("/admin/applications/eff-pii-lift/policy",
                      json={"pii_detection": "off", "capture_io": "off"}).status_code == 200
    r = client.put("/admin/applications/eff-pii-lift/policy",
                   json={"pii_detection": "presidio", "capture_io": "redacted"})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["pii_detection"] == "presidio"
    assert r.json()["policy"]["capture_io"] == "redacted"


def test_onprem_only_cannot_reach_full_even_with_manual_creds(client):
    _login(client)
    client.post("/admin/applications", json={"id": "onprem-app", "name": "OnpremApp",
                                             "default_residency": "onprem_only"})
    # Valid, well-formed manual creds — proves the block below is the
    # residency clamp, not the missing-project check (CLAUDE.md rule 8:
    # residency beats eval; onprem_only must never be lifted to unlock 'full').
    r = client.put("/admin/applications/onprem-app/langfuse?verify=false", json={
        "host": "https://onprem-langfuse:3000", "public_key": "pk",
        "secret_key": "sk", "project_id": "proj_onprem"})
    assert r.status_code == 200, r.text
    r = client.put("/admin/applications/onprem-app/policy", json={"capture_io": "full"})
    assert r.status_code == 422
    assert "no-protection posture" in r.text


# --- policy_mode (enforced | passthrough) -----------------------------------

def test_policy_mode_passthrough_accepted_for_onprem_only_app(client):
    # THE headline case (MillWise): "run only on my hardware, and don't touch
    # my data". Placement and protection are independent axes now, so
    # onprem_only + passthrough is a coherent, honest configuration — no more
    # lying about residency to obtain a protection posture.
    _login(client)
    client.post("/admin/applications", json={"id": "millwise", "name": "MillWise",
                                             "default_residency": "onprem_only"})
    r = client.put("/admin/applications/millwise/policy",
                   json={"residency": "onprem_only", "policy_mode": "passthrough"})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["policy_mode"] == "passthrough"
    got = client.get("/admin/applications/millwise").json()
    assert got["policy"]["policy_mode"] == "passthrough"
    # residency is untouched by the posture change (rule 3 still holds)
    assert got["policy"]["residency"] == "onprem_only"


def test_policy_mode_passthrough_unlocks_full_capture_for_onprem_app(client):
    # The point of the feature: onprem_only + passthrough + capture_io='full'
    # into the app's OWN Langfuse project. This is a 422 without policy_mode.
    _login(client)
    client.post("/admin/applications", json={"id": "pt-full", "name": "PtFull",
                                             "default_residency": "onprem_only"})
    assert client.put("/admin/applications/pt-full/langfuse?verify=false", json={
        "host": "https://pt-full-langfuse:3000", "public_key": "pk",
        "secret_key": "sk", "project_id": "proj_pt_full"}).status_code == 200
    # enforced (the default) -> still refused: no declared posture
    r = client.put("/admin/applications/pt-full/policy",
                   json={"residency": "onprem_only", "capture_io": "full"})
    assert r.status_code == 422
    assert "no-protection posture" in r.text
    # declared passthrough -> permitted
    r = client.put("/admin/applications/pt-full/policy",
                   json={"residency": "onprem_only", "policy_mode": "passthrough",
                         "capture_io": "full"})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["capture_io"] == "full"
    assert r.json()["policy"]["policy_mode"] == "passthrough"


def test_policy_mode_passthrough_full_still_needs_own_langfuse(client):
    # passthrough relaxes the residency condition on 'full', NEVER the
    # own-project condition — raw I/O stays tenant-isolated (rule 2).
    _login(client)
    client.post("/admin/applications", json={"id": "pt-nolf", "name": "PtNoLf",
                                             "default_residency": "onprem_only"})
    r = client.put("/admin/applications/pt-nolf/policy",
                   json={"policy_mode": "passthrough", "capture_io": "full"})
    assert r.status_code == 422
    assert "project" in r.text.lower()


def test_policy_mode_passthrough_rejects_redacted_capture(client):
    # Same sanitized-prompt seam as pii_detection off: the redacted exporter
    # reuses the gate's sanitized prompt, which is raw in passthrough.
    _login(client)
    client.post("/admin/applications", json={"id": "pt-redact", "name": "PtRedact"})
    r = client.put("/admin/applications/pt-redact/policy",
                   json={"policy_mode": "passthrough", "capture_io": "redacted"})
    assert r.status_code == 422
    assert "capture_io" in r.text.lower()
    assert "passthrough" in r.text.lower()


def test_policy_mode_effective_reevaluates_on_capture_only_put(client):
    # Effective-value clamp: a STORED passthrough app must not be pushed to
    # capture_io='redacted' by a PUT that never mentions policy_mode.
    _login(client)
    client.post("/admin/applications", json={"id": "pt-eff", "name": "PtEff"})
    assert client.put("/admin/applications/pt-eff/policy",
                      json={"policy_mode": "passthrough",
                            "capture_io": "off"}).status_code == 200
    r = client.put("/admin/applications/pt-eff/policy", json={"capture_io": "redacted"})
    assert r.status_code == 422, r.text
    assert "passthrough" in r.text.lower()
    # nothing from the rejected write was persisted
    got = client.get("/admin/applications/pt-eff").json()
    assert got["policy"]["capture_io"] == "off"


def test_policy_rejects_bad_policy_mode(client):
    _login(client)
    client.post("/admin/applications", json={"id": "pt-bad", "name": "PtBad"})
    r = client.put("/admin/applications/pt-bad/policy", json={"policy_mode": "bogus"})
    assert r.status_code == 422
    assert "policy_mode" in r.text.lower()


def test_policy_deployment_ceiling_blocks_passthrough(monkeypatch):
    # allow_app_passthrough: false is an install-wide floor — no app may reach
    # passthrough, whatever its own policy says (mirrors the pii-downgrade
    # ceiling test above).
    monkeypatch.setenv("SP_ALLOW_APP_PASSTHROUGH", "false")
    with TestClient(create_app()) as c:
        _login(c)
        c.post("/admin/applications", json={"id": "pt-locked", "name": "PtLocked"})
        r = c.put("/admin/applications/pt-locked/policy",
                  json={"policy_mode": "passthrough"})
        assert r.status_code == 422
        assert "disabled" in r.text.lower()
        # enforced is of course still writable
        assert c.put("/admin/applications/pt-locked/policy",
                     json={"policy_mode": "enforced"}).status_code == 200


def test_policy_deployment_default_passthrough_is_seen_by_clamps(monkeypatch):
    # eff_policy_mode falls through to serving.default_policy_mode (unlike
    # eff_pii, deliberately): an app that never sets policy_mode is just as
    # unprotected as one that does, so the redacted seam must still fire.
    monkeypatch.setenv("SP_DEFAULT_POLICY_MODE", "passthrough")
    with TestClient(create_app()) as c:
        _login(c)
        c.post("/admin/applications", json={"id": "pt-default", "name": "PtDefault"})
        r = c.put("/admin/applications/pt-default/policy",
                  json={"capture_io": "redacted"})
        assert r.status_code == 422, r.text
        assert "passthrough" in r.text.lower()
        # and an explicit per-app opt-out of the global posture is honoured
        assert c.put("/admin/applications/pt-default/policy",
                     json={"policy_mode": "enforced",
                           "capture_io": "redacted"}).status_code == 200


def test_me_exposes_readonly_deployment_envelope(client):
    """The console renders "(global default)" for any null per-app field and
    decides whether a posture is offerable at all. Both need the deployment's
    own values, so /admin/me carries them alongside the session identity."""
    _login(client)
    r = client.get("/admin/me")
    assert r.status_code == 200
    body = r.json()
    assert body["admin_id"]
    d = body["deployment"]
    assert set(d) == {"default_policy_mode", "default_pii_detection",
                      "default_capture_io", "reject_stream_requests",
                      "allow_app_passthrough", "allow_app_pii_downgrade",
                      "quality_floors", "langfuse_provisioning"}
    # Mirrors config, not a hardcoded guess: an install that flips a ceiling
    # must see the flip here or the UI will offer a posture the write refuses.
    from app.config.loader import load_settings
    s = load_settings()
    assert d["default_policy_mode"] == s.serving.default_policy_mode
    assert d["allow_app_passthrough"] == s.serving.allow_app_passthrough
    assert d["allow_app_pii_downgrade"] == s.serving.allow_app_pii_downgrade
    assert d["default_capture_io"] == s.serving.observability.langfuse.capture_io
    assert d["langfuse_provisioning"] is False   # B15(c): off by default
    assert d["quality_floors"] == {
        "mode": s.routing.quality_floors.mode,
        "workloads": dict(s.routing.quality_floors.workloads)}


def test_me_deployment_envelope_still_requires_admin(client):
    """The envelope names the deployment's ceilings; it rides on the
    admin-authed route and must not become readable without a session."""
    assert client.get("/admin/me").status_code == 401


# --- PolicyIn.reset: putting a field back to NULL ---------------------------
# The PUT is a merge (`exclude_none=True`), so `null` means "leave it alone" and
# a set field could never be returned to NULL = "inherit the deployment
# default". `reset` names the fields to clear, applied AFTER the merge and
# judged by the same clamps on the same effective values.

def test_policy_reset_returns_a_field_to_inherit(client):
    # Round trip: set -> reset -> the column is NULL again, and the merge is
    # untouched for every field the reset didn't name.
    _login(client)
    client.post("/admin/applications", json={"id": "rst-basic", "name": "RstBasic"})
    assert client.put("/admin/applications/rst-basic/policy",
                      json={"pii_score_threshold": 0.85, "max_rpm": 20,
                            "allowed_providers": ["onprem"]}).status_code == 200
    r = client.put("/admin/applications/rst-basic/policy",
                   json={"reset": ["pii_score_threshold", "allowed_providers"]})
    assert r.status_code == 200, r.text
    got = client.get("/admin/applications/rst-basic").json()["policy"]
    assert got["pii_score_threshold"] is None
    assert got["allowed_providers"] is None
    # merge semantics unchanged: an unmentioned field keeps its stored value
    assert got["max_rpm"] == 20


def test_policy_reset_rejects_an_unknown_field_name(client):
    # A typo'd name must never be silently dropped — that would leave the
    # operator believing a field was cleared when it is still set.
    _login(client)
    client.post("/admin/applications", json={"id": "rst-typo", "name": "RstTypo"})
    assert client.put("/admin/applications/rst-typo/policy",
                      json={"max_rpm": 7}).status_code == 200
    r = client.put("/admin/applications/rst-typo/policy",
                   json={"reset": ["max_rpm", "pii_detecton"]})
    assert r.status_code == 422
    assert "pii_detecton" in r.text
    # fail closed: the whole write is refused, including the legal half
    assert client.get("/admin/applications/rst-typo").json()["policy"]["max_rpm"] == 7


def test_policy_reset_and_value_for_the_same_field_is_refused(client):
    # "clear it" + "set it to X" in one request is a contradiction. Refused
    # rather than resolved by a silent precedence rule, because on policy_mode
    # or capture_io either guess silently changes the app's protection posture.
    _login(client)
    client.post("/admin/applications", json={"id": "rst-both", "name": "RstBoth"})
    assert client.put("/admin/applications/rst-both/policy",
                      json={"policy_mode": "passthrough"}).status_code == 200
    r = client.put("/admin/applications/rst-both/policy",
                   json={"policy_mode": "enforced", "reset": ["policy_mode"]})
    assert r.status_code == 422
    assert "policy_mode" in r.text
    got = client.get("/admin/applications/rst-both").json()["policy"]
    assert got["policy_mode"] == "passthrough"   # nothing applied


def test_policy_reset_of_policy_mode_cannot_strand_raw_capture_on_an_onprem_app(client):
    """Regression guard on CLAUDE.md rules 2/8, not a shape check.

    onprem_only + passthrough + capture_io=full is legal: the operator has
    explicitly declared the app unprotected, so raw I/O into its OWN Langfuse
    project is coherent. Resetting `policy_mode` ALONE reverts the posture to
    the deployment default (`enforced`) — which would leave an ENFORCED
    onprem_only application storing raw telemetry, precisely the state the
    capture clamp exists to forbid. The reset must be judged on the effective
    post-reset posture and the whole write refused.
    """
    _login(client)
    client.post("/admin/applications", json={"id": "rst-posture", "name": "RstPosture",
                                             "default_residency": "onprem_only"})
    assert client.put("/admin/applications/rst-posture/langfuse?verify=false", json={
        "host": "https://rst-posture-langfuse:3000", "public_key": "pk",
        "secret_key": "sk", "project_id": "proj_rst_posture"}).status_code == 200
    assert client.put("/admin/applications/rst-posture/policy",
                      json={"residency": "onprem_only", "policy_mode": "passthrough",
                            "capture_io": "full"}).status_code == 200

    r = client.put("/admin/applications/rst-posture/policy",
                   json={"reset": ["policy_mode"]})
    assert r.status_code == 422, r.text
    assert "no-protection posture" in r.text
    # Fail closed: the app is still in the declared, coherent posture — the
    # rejected write left no half-applied state behind.
    got = client.get("/admin/applications/rst-posture").json()["policy"]
    assert got["policy_mode"] == "passthrough"
    assert got["capture_io"] == "full"


def test_policy_reset_of_policy_mode_allowed_once_raw_capture_is_dropped(client):
    # The counterpart to the guard above: the clamp is not a trap. Clearing the
    # posture back to the deployment default is fine the moment raw capture goes
    # with it, in one atomic write.
    _login(client)
    client.post("/admin/applications", json={"id": "rst-posture-ok",
                                             "name": "RstPostureOk",
                                             "default_residency": "onprem_only"})
    assert client.put("/admin/applications/rst-posture-ok/langfuse?verify=false", json={
        "host": "https://rst-posture-ok-langfuse:3000", "public_key": "pk",
        "secret_key": "sk", "project_id": "proj_rst_posture_ok"}).status_code == 200
    assert client.put("/admin/applications/rst-posture-ok/policy",
                      json={"residency": "onprem_only", "policy_mode": "passthrough",
                            "capture_io": "full"}).status_code == 200
    r = client.put("/admin/applications/rst-posture-ok/policy",
                   json={"capture_io": "off", "reset": ["policy_mode"]})
    assert r.status_code == 200, r.text
    got = client.get("/admin/applications/rst-posture-ok").json()["policy"]
    assert got["policy_mode"] is None      # inherits `enforced` again
    assert got["capture_io"] == "off"
    assert got["residency"] == "onprem_only"   # placement untouched (rule 2a)


def test_policy_reset_of_residency_does_not_change_the_capture_verdict(client):
    # Before B31 a residency reset could flip the capture verdict, because the
    # posture rule applied to onprem_only alone. It now applies at every
    # residency, so placement has no bearing on it (rule 2a): an `any`-pinned
    # passthrough + full app reset back to its onprem_only default stays legal,
    # and an enforced app could never have held `full` in the first place.
    _login(client)
    client.post("/admin/applications", json={"id": "rst-residency", "name": "RstResidency",
                                             "default_residency": "onprem_only"})
    assert client.put("/admin/applications/rst-residency/langfuse?verify=false", json={
        "host": "https://rst-residency-langfuse:3000", "public_key": "pk",
        "secret_key": "sk", "project_id": "proj_rst_residency"}).status_code == 200
    assert client.put("/admin/applications/rst-residency/policy",
                      json={"residency": "any", "capture_io": "full"}).status_code == 422
    assert client.put("/admin/applications/rst-residency/policy",
                      json={"residency": "any", "capture_io": "full",
                            "policy_mode": "passthrough"}).status_code == 200
    r = client.put("/admin/applications/rst-residency/policy",
                   json={"reset": ["residency"]})
    assert r.status_code == 200, r.text
    got = client.get("/admin/applications/rst-residency").json()["policy"]
    assert got["residency"] is None
    assert got["capture_io"] == "full"


def test_policy_reset_of_pii_detection_is_never_a_downgrade(client):
    # eff_pii deliberately does NOT fall through to the global default, so
    # clearing the override lands on None = "inherit the deployment's live
    # detector". That is the state of an app that never overrode the field, so
    # the downgrade clamp correctly does not fire.
    _login(client)
    client.post("/admin/applications", json={"id": "rst-pii", "name": "RstPii"})
    assert client.put("/admin/applications/rst-pii/policy",
                      json={"pii_detection": "off", "capture_io": "off"}).status_code == 200
    r = client.put("/admin/applications/rst-pii/policy",
                   json={"reset": ["pii_detection"]})
    assert r.status_code == 200, r.text
    assert client.get("/admin/applications/rst-pii").json()["policy"]["pii_detection"] is None


def test_policy_reset_respects_the_passthrough_deployment_ceiling(monkeypatch):
    # The ceiling keys on the EFFECTIVE value, so it must fire when the reset
    # itself is what lands the app on a forbidden deployment default: a
    # deployment can run default_policy_mode=passthrough with
    # allow_app_passthrough=false, and clearing an app's explicit `enforced`
    # would drop it into the posture the deployment forbids.
    monkeypatch.setenv("SP_DEFAULT_POLICY_MODE", "passthrough")
    monkeypatch.setenv("SP_ALLOW_APP_PASSTHROUGH", "false")
    with TestClient(create_app()) as c:
        _login(c)
        c.post("/admin/applications", json={"id": "rst-ceiling", "name": "RstCeiling"})
        assert c.put("/admin/applications/rst-ceiling/policy",
                     json={"policy_mode": "enforced"}).status_code == 200
        r = c.put("/admin/applications/rst-ceiling/policy",
                  json={"reset": ["policy_mode"]})
        assert r.status_code == 422, r.text
        assert "disabled" in r.text.lower()
        assert c.get("/admin/applications/rst-ceiling").json()["policy"]["policy_mode"] == "enforced"


def test_policy_in_fields_match_the_store_authority(client):
    # `reset` names are validated against store.POLICY_FIELDS, and the
    # contradiction check reads the same names off PolicyIn. If the two drift,
    # a new column becomes resettable-but-not-settable (or vice versa) and the
    # contradiction check silently stops covering it.
    from app.api.admin_routes import PolicyIn
    from app.apps.store import POLICY_FIELDS
    assert set(PolicyIn.model_fields) - {"reset"} == set(POLICY_FIELDS)


def test_policy_put_unrelated_to_capture_never_decrypts_langfuse_creds(client, monkeypatch):
    """An unrelated policy edit must not depend on the app's Langfuse secret
    being decryptable.

    `load_app_langfuse` decrypts the stored secret; ciphertext left behind by a
    key rotation can raise (decrypt_secret swallows Fernet errors, not a
    UnicodeDecodeError on garbage plaintext). The old clamp only reached that
    lookup inside `if eff_capture == "full"`, so the compiler is handed a
    CALLABLE and `validate_effective` invokes it only for the rule that needs
    it. Resolved eagerly, a `max_rpm` edit would 500 for that app.
    """
    _login(client)
    client.post("/admin/applications", json={"id": "lf-rotated", "name": "LfRotated"})
    from app.apps import langfuse_provision

    def _boom(_app):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(langfuse_provision, "load_app_langfuse", _boom)
    r = client.put("/admin/applications/lf-rotated/policy", json={"max_rpm": 20})
    assert r.status_code == 200, r.text
    assert client.get("/admin/applications/lf-rotated").json()["policy"]["max_rpm"] == 20

    # ...and the lookup is still made when the verdict actually turns on it, so
    # this is laziness, not a dropped rule.
    with pytest.raises(UnicodeDecodeError):
        client.put("/admin/applications/lf-rotated/policy", json={"capture_io": "full"})


# --- default_residency is an enum, at both doors ------------------------------
#
# Found by the Task 10 Hypothesis harness. `CreateAppIn.default_residency` and
# `UpdateAppIn.default_residency` were plain `str` with no enum check, and a
# policy row with a null `residency` inherits `app.default_residency` -- so a
# typo became that app's PLACEMENT. Combined with the (now fixed) fail-open in
# `_placement_providers`, an app the operator meant to pin on-prem was routed
# to cloud. Both doors validate now; the placement path fails closed as well
# (tests/policy_compiler/test_invariants.py::
# test_unparseable_residency_fails_closed_in_the_context_path).

def test_create_application_rejects_a_bad_default_residency(client):
    _login(client)
    r = client.post("/admin/applications",
                    json={"id": "bad-res", "name": "BadRes",
                          "default_residency": "ONPREM_ONLY"})
    assert r.status_code == 422, r.text
    assert "default_residency" in r.text
    # ...and nothing was created.
    assert client.get("/admin/applications/bad-res").status_code == 404


def test_patch_application_rejects_a_bad_default_residency(client):
    _login(client)
    client.post("/admin/applications", json={"id": "res-patch", "name": "ResPatch",
                                             "default_residency": "onprem_only"})
    r = client.patch("/admin/applications/res-patch",
                     json={"default_residency": ""})
    assert r.status_code == 422, r.text
    # The stored placement is untouched by the refused write.
    got = client.get("/admin/applications/res-patch").json()
    assert got["default_residency"] == "onprem_only"


def test_application_accepts_every_legal_default_residency(client):
    _login(client)
    for i, value in enumerate(("any", "private_cloud_ok", "onprem_only")):
        r = client.post("/admin/applications",
                        json={"id": f"res-ok-{i}", "name": "ResOk",
                              "default_residency": value})
        assert r.status_code == 200, r.text


def test_policy_rejects_bad_capture_io(client):
    """B27: capture_io is validated like its sibling enums, not stored verbatim."""
    _login(client)
    client.post("/admin/applications", json={"id": "capapp", "name": "Cap"})
    r = client.put("/admin/applications/capapp/policy", json={"capture_io": "bogus_capture"})
    assert r.status_code == 422
    assert "capture_io" in r.text
    stored = client.get("/admin/applications/capapp").json()
    assert "bogus_capture" not in str(stored)
    for ok in ("off", "redacted"):
        assert client.put("/admin/applications/capapp/policy",
                          json={"capture_io": ok}).status_code == 200


# --- B80: per-app quality floors and floor mode ------------------------------

def _qf_app(client, app_id):
    _login(client)
    client.post("/admin/applications", json={"id": app_id, "name": app_id})
    return f"/admin/applications/{app_id}/policy"


def test_policy_in_quality_floors_validation(client):
    url = _qf_app(client, "qf-val")
    ok = client.put(url, json={"quality_floors": {"claims": 0.8}})
    assert ok.status_code == 200, ok.text
    for bad in ({"Claims": 0.8}, {"claims": 0}, {"claims": 2}, {"claims": True}, [1]):
        r = client.put(url, json={"quality_floors": bad})
        assert r.status_code == 422, (bad, r.text)
        assert "quality_floors" in r.text, (bad, r.text)
    got = client.get("/admin/applications/qf-val").json()["policy"]
    assert got["quality_floors"] == {"claims": 0.8}


def test_policy_in_quality_floor_mode_validation(client):
    url = _qf_app(client, "qf-mode")
    assert client.put(url, json={"quality_floor_mode": "shadow"}).status_code == 200
    r = client.put(url, json={"quality_floor_mode": "on"})
    assert r.status_code == 422
    assert "quality_floor_mode" in r.text


def test_quality_floors_reset_to_inherit(client):
    url = _qf_app(client, "qf-reset")
    assert client.put(url, json={"quality_floors": {"claims": 0.8},
                                 "quality_floor_mode": "enforce"}).status_code == 200
    r = client.put(url, json={"reset": ["quality_floors", "quality_floor_mode"]})
    assert r.status_code == 200, r.text
    got = client.get("/admin/applications/qf-reset").json()["policy"]
    assert got["quality_floors"] is None
    assert got["quality_floor_mode"] is None


def test_app_floor_below_deployment_floor_still_saves(client):
    url = _qf_app(client, "qf-low")
    settings = client.app.state.settings
    settings.routing.quality_floors.workloads["claims"] = 0.9
    r = client.put(url, json={"quality_floors": {"claims": 0.7}})
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["quality_floors"] == {"claims": 0.7}
