"""B153: a PUT that omits `api_key_env` keeps the stored env-var NAME, just as an
omitted `api_key` keeps the stored encrypted key. The probe is the real one
against an upstream that accepts exactly one bearer token, so losing the key
shows up as a 401 -> saved disabled (the original symptom)."""
from __future__ import annotations

import pytest

from tests.test_onboard_api_key_stored import (BODY, KEY, SLUG, _Upstream, _client,
                                               _db_row, _enc_key, _listed)  # noqa: F401

ENV = "RF_B153_ENV"


def _put(c, body):
    return c.put(f"/admin/infra/models/{SLUG}", json=body)


def _onboard_env(c):
    r = c.post("/admin/infra/models", json={**BODY, "api_key_env": ENV})
    assert r.status_code == 200 and r.json()["enabled"] is True
    assert _db_row(c).api_key_env == ENV


def test_omitting_both_key_fields_keeps_env_row_unchanged(monkeypatch):
    monkeypatch.setenv(ENV, KEY)
    _Upstream(monkeypatch, accepted=KEY)
    with _client() as c:
        _onboard_env(c)
        r = _put(c, {**BODY, "display_name": "Renamed"})
        assert r.status_code == 200
        assert r.json()["enabled"] is True and r.json()["probe_status"] == "healthy"
        assert r.json()["api_key_source"] == "env"
        row = _db_row(c)
        assert row.api_key_env == ENV and row.api_key_enc is None
        assert row.enabled is True and row.display_name == "Renamed"
        assert _listed(c)["api_key_source"] == "env"


def test_omitting_both_key_fields_keeps_stored_key_unchanged(monkeypatch):
    _Upstream(monkeypatch, accepted=KEY)
    with _client() as c:
        assert c.post("/admin/infra/models", json={**BODY, "api_key": KEY}).status_code == 200
        enc = _db_row(c).api_key_enc
        r = _put(c, {**BODY, "display_name": "Renamed"})
        assert r.status_code == 200 and r.json()["enabled"] is True
        row = _db_row(c)
        assert row.api_key_enc == enc and row.api_key_env is None and row.enabled
        assert _listed(c)["api_key_source"] == "stored"


def test_explicit_switches_in_both_directions_still_work(monkeypatch):
    monkeypatch.setenv(ENV, KEY)
    _Upstream(monkeypatch, accepted=KEY)
    with _client() as c:
        _onboard_env(c)
        # env -> stored
        assert _put(c, {**BODY, "api_key": KEY}).status_code == 200
        row = _db_row(c)
        assert row.api_key_enc and row.api_key_env is None
        # stored -> env
        assert _put(c, {**BODY, "api_key_env": ENV}).status_code == 200
        row = _db_row(c)
        assert row.api_key_enc is None and row.api_key_env == ENV and row.enabled


def test_explicit_clears_still_clear(monkeypatch):
    monkeypatch.setenv(ENV, KEY)
    _Upstream(monkeypatch, accepted=KEY)
    with _client() as c:
        _onboard_env(c)
        r = _put(c, {**BODY, "api_key_env": None})        # explicit null clears the name
        assert r.status_code == 200 and r.json()["probe_status"] == "unauthorized"
        row = _db_row(c)
        assert row.api_key_env is None and row.api_key_enc is None and not row.enabled
        _onboard_env_again = _put(c, {**BODY, "api_key_env": ENV})
        assert _onboard_env_again.json()["enabled"] is True
        # `api_key: null` (documented clear) also removes an env name
        r = _put(c, {**BODY, "api_key": None})
        assert r.status_code == 200
        assert _db_row(c).api_key_env is None


@pytest.mark.parametrize("mode", ["env", "stored"])
def test_get_response_copied_into_put_round_trips(monkeypatch, mode):
    monkeypatch.setenv(ENV, KEY)
    _Upstream(monkeypatch, accepted=KEY)
    with _client() as c:
        if mode == "env":
            _onboard_env(c)
        else:
            assert c.post("/admin/infra/models", json={**BODY, "api_key": KEY}).status_code == 200
        before = _db_row(c)
        keys = (before.api_key_enc, before.api_key_env)
        listed = dict(_listed(c))                         # every field the GET returns
        r = _put(c, listed)
        assert r.status_code == 200, r.text
        assert r.json()["enabled"] is True and r.json()["probe_status"] == "healthy"
        after = _db_row(c)
        assert (after.api_key_enc, after.api_key_env) == keys and after.enabled
        assert _listed(c)["api_key_source"] == mode
        assert KEY not in r.text


def test_preserved_env_name_does_not_follow_endpoint_to_a_new_host(monkeypatch):
    monkeypatch.setenv(ENV, KEY)
    up = _Upstream(monkeypatch, accepted=KEY)
    with _client() as c:
        _onboard_env(c)
        up.seen.clear()
        r = _put(c, {**BODY, "endpoint": "http://elsewhere:9000/v1"})
        assert r.status_code == 422 and up.seen == []
        assert _db_row(c).endpoint == BODY["endpoint"]
        # re-stating the env name (or clearing it) is an explicit choice
        assert _put(c, {**BODY, "endpoint": "http://elsewhere:9000/v1",
                        "api_key_env": ENV}).status_code == 200
