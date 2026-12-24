"""B148: `/health` reports the running release, from `ROUTEFORGE_VERSION`.

Requested by DevFoundry (F-1224) so its Model gateway page can show the
running release. The value is exactly what the image was built with (the
Dockerfile's `RELEASE_VERSION` build arg); when it is unset or empty the key
is OMITTED -- a consumer reads a missing field as "version not given", never
a guessed or placeholder value. `ROUTEFORGE_COMMIT` (build arg
`RELEASE_COMMIT`) follows the same rules; nothing else is added.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def _health(monkeypatch, **env) -> tuple[dict, TestClient]:
    for k in ("ROUTEFORGE_VERSION", "ROUTEFORGE_COMMIT"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    c = TestClient(create_app())
    r = c.get("/health")
    assert r.status_code == 200
    return r.json(), c


def test_health_reports_the_release_version_exactly(monkeypatch):
    body, c = _health(monkeypatch, ROUTEFORGE_VERSION="0.50.0")
    assert body["version"] == "0.50.0"
    assert body["status"] == "ok"
    assert c.app.version == "0.50.0"


def test_health_version_is_the_env_string_verbatim(monkeypatch):
    body, _ = _health(monkeypatch, ROUTEFORGE_VERSION="0.50.0-rc.1+lab")
    assert body["version"] == "0.50.0-rc.1+lab"


@pytest.mark.parametrize("value", [None, ""])
def test_health_omits_version_when_not_given(monkeypatch, value):
    env = {} if value is None else {"ROUTEFORGE_VERSION": value}
    body, c = _health(monkeypatch, **env)
    assert "version" not in body
    assert "commit" not in body
    assert c.app.version == "0.1.0"


def test_health_reports_commit_only_when_passed_explicitly(monkeypatch):
    body, _ = _health(monkeypatch, ROUTEFORGE_VERSION="0.50.0",
                      ROUTEFORGE_COMMIT="abc1234")
    assert (body["version"], body["commit"]) == ("0.50.0", "abc1234")
    body, _ = _health(monkeypatch, ROUTEFORGE_VERSION="0.50.0",
                      ROUTEFORGE_COMMIT="")
    assert "commit" not in body


def test_version_is_read_once_at_startup(monkeypatch):
    body, c = _health(monkeypatch, ROUTEFORGE_VERSION="0.50.0")
    monkeypatch.setenv("ROUTEFORGE_VERSION", "9.9.9")
    assert c.get("/health").json()["version"] == "0.50.0"
