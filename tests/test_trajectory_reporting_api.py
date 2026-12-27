"""B72 step 4: `GET /admin/applications/{app_id}/trajectories[/{key}]`.

Admin session: any application. Service credential: its own application only
(403 for another, before anything is read). Content-free responses."""
from __future__ import annotations

import asyncio
import datetime as dt

from app.apps import store as apps_store
from app.apps.models import TrajectoryEnvelope
from app.policy.trajectory import ANONYMOUS_KEY
from tests.test_admin_api import _login
from tests.test_attempt_scoped_tokens import _bearer, _logout, _service_credential

K1, K2, K3 = "1" * 32, "2" * 32, "3" * 32


def _seed(app, rows):
    """rows: (request_id, application_id, trajectory_key, minutes_ago, extra)."""
    now = dt.datetime.now(dt.timezone.utc)

    async def go():
        async with app.state.db.session() as s:
            for rid, app_id, key, ago, extra in rows:
                row = dict(
                    request_id=rid, application_id=app_id, trajectory_key=key,
                    ts=now - dt.timedelta(minutes=ago), status="ok",
                    chosen="onprem/m", eligible=["onprem/m", "cloud/x"],
                    attempts=["onprem/m"], cost_usd=0.01, latency_ms=10.0,
                    prompt_tokens=100, completion_tokens=5)
                await apps_store.write_outcome(s, {**row, **extra})
            await s.commit()
    asyncio.run(go())


def _envelope(app, app_id, key, types, expires_in_min):
    now = dt.datetime.now(dt.timezone.utc)

    async def go():
        async with app.state.db.session() as s:
            s.add(TrajectoryEnvelope(application_id=app_id, trajectory_key=key,
                                     entity_types=types, updated_at=now,
                                     expires_at=now + dt.timedelta(minutes=expires_in_min)))
            await s.commit()
    asyncio.run(go())


def _setup(client):
    _seed(client.app, [
        ("a1", "acme", K1, 30, {}),
        ("a2", "acme", K1, 20, {"chosen": "cloud/x", "attempts": ["cloud/x"]}),
        ("a3", "acme", K1, 10, {"onprem_only": True, "placement_raised_to": "onprem_only",
                                "placement_raised_by": ["US_SSN"],
                                "eligible": ["onprem/m"]}),
        ("a4", "acme", K2, 5, {}),
        ("a5", "acme", None, 1, {}),                         # no trajectory
        ("a6", "acme", K3, 60 * 24 * 10, {}),                # outside the default window
        ("h1", "hospital", K1, 2, {}),                       # same key, other app
    ])


def test_list_groups_by_key_newest_first_scoped_to_app(client):
    _setup(client)
    _login(client)
    r = client.get("/admin/applications/acme/trajectories")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["application_id"] == "acme"
    items = body["trajectories"]
    assert [t["trajectory_key"] for t in items] == [K2, K1]
    t1 = items[1]
    assert t1["calls"] == 3 and t1["served"] == 3
    assert abs(t1["cost_usd"] - 0.03) < 1e-9
    assert t1["models_used"] == 2
    assert t1["onprem_only_calls"] == 1 and t1["placement_raised_calls"] == 1
    assert t1["prompt_tokens"] == 300 and t1["cached_prompt_tokens"] is None
    assert t1["anonymous"] is False
    assert body["next_offset"] is None


def test_list_pages_and_window(client):
    _setup(client)
    _login(client)
    first = client.get("/admin/applications/acme/trajectories", params={"limit": 1}).json()
    assert [t["trajectory_key"] for t in first["trajectories"]] == [K2]
    assert first["next_offset"] == 1
    second = client.get("/admin/applications/acme/trajectories",
                        params={"limit": 1, "offset": 1}).json()
    assert [t["trajectory_key"] for t in second["trajectories"]] == [K1]
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)).isoformat()
    wide = client.get("/admin/applications/acme/trajectories", params={"since": since}).json()
    assert {t["trajectory_key"] for t in wide["trajectories"]} == {K1, K2, K3}
    assert client.get("/admin/applications/acme/trajectories",
                      params={"limit": 0}).status_code == 422
    assert client.get("/admin/applications/acme/trajectories",
                      params={"limit": 201}).status_code == 422
    assert client.get("/admin/applications/acme/trajectories",
                      params={"since": "yesterday"}).status_code == 422
    # Fix round 1: at most 31 days wide (I1), and since <= until (M5).
    too_wide = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=32)).isoformat()
    assert client.get("/admin/applications/acme/trajectories",
                      params={"since": too_wide}).status_code == 422
    later = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).isoformat()
    assert client.get("/admin/applications/acme/trajectories",
                      params={"since": later}).status_code == 422
    assert client.get(f"/admin/applications/acme/trajectories/{K1}",
                      params={"since": later}).status_code == 422


def test_detail_summary_timeline_and_live_envelope(client):
    _setup(client)
    _envelope(client.app, "acme", K1, ["US_SSN"], 60)
    _envelope(client.app, "acme", K1, ["PERSON"], -5)          # expired: not shown
    _envelope(client.app, "hospital", K1, ["EMAIL_ADDRESS"], 60)  # other app
    _login(client)
    r = client.get(f"/admin/applications/acme/trajectories/{K1}")
    assert r.status_code == 200, r.text
    body = r.json()
    s = body["summary"]
    assert s["calls"] == 3 and s["model_switches"] == 2
    assert s["switches_by_cause"] == {"score": 1, "policy": 1}
    assert s["placement_tightenings"][0]["raised_by"] == ["US_SSN"]
    assert [c["request_id"] for c in body["calls"]] == ["a1", "a2", "a3"]
    assert body["envelope"]["live_entity_types"] == ["US_SSN"]
    assert body["envelope"]["expires_at"] is not None
    # acme's trajectory_mode is off: nothing is inherited, whatever is stored.
    assert body["envelope"]["trajectory_mode"] == "off"
    assert body["envelope"]["inherit_scope"] == "none"
    assert body["envelope"]["next_call_inherits"] == []
    assert body["truncated"] is False


def test_detail_errors(client):
    _setup(client)
    _login(client)
    assert client.get("/admin/applications/acme/trajectories/not-a-key").status_code == 422
    assert client.get(f"/admin/applications/acme/trajectories/{'9' * 32}").status_code == 404
    assert client.get(f"/admin/applications/nope/trajectories/{K1}").status_code == 404
    assert client.get("/admin/applications/nope/trajectories").status_code == 404


def test_detail_truncates(client, monkeypatch):
    from app.api import admin_routes
    monkeypatch.setattr(admin_routes, "TRAJECTORY_DETAIL_MAX_ROWS", 2)
    _setup(client)
    _login(client)
    body = client.get(f"/admin/applications/acme/trajectories/{K1}").json()
    # Fix round 1 (I3): a page is the NEWEST rows, summarised oldest first.
    assert body["truncated"] is True and body["summary"]["calls"] == 2
    assert [c["request_id"] for c in body["calls"]] == ["a2", "a3"]
    assert body["next_offset"] == 2
    older = client.get(f"/admin/applications/acme/trajectories/{K1}",
                       params={"offset": 2}).json()
    assert [c["request_id"] for c in older["calls"]] == ["a1"]
    assert older["truncated"] is False and older["next_offset"] is None


def test_anonymous_key_is_reachable(client):
    _seed(client.app, [("s1", "acme", ANONYMOUS_KEY, 3, {})])
    _login(client)
    items = client.get("/admin/applications/acme/trajectories").json()["trajectories"]
    assert items[0]["trajectory_key"] == ANONYMOUS_KEY and items[0]["anonymous"] is True
    r = client.get(f"/admin/applications/acme/trajectories/{ANONYMOUS_KEY}")
    assert r.status_code == 200 and r.json()["summary"]["anonymous"] is True


def test_service_credential_sees_only_its_own_app(client):
    _setup(client)
    svc = _service_credential(client, "acme")
    _logout(client)
    own = client.get("/admin/applications/acme/trajectories", headers=_bearer(svc))
    assert own.status_code == 200
    assert {t["trajectory_key"] for t in own.json()["trajectories"]} == {K1, K2}
    assert client.get(f"/admin/applications/acme/trajectories/{K1}",
                      headers=_bearer(svc)).status_code == 200
    other = client.get("/admin/applications/hospital/trajectories", headers=_bearer(svc))
    assert other.status_code == 403 and "h1" not in other.text
    assert client.get(f"/admin/applications/hospital/trajectories/{K1}",
                      headers=_bearer(svc)).status_code == 403
    # an unknown app is 403 too: a credential learns nothing about other apps
    assert client.get("/admin/applications/nope/trajectories",
                      headers=_bearer(svc)).status_code == 403


def test_no_auth_and_app_token_are_401(client):
    _setup(client)
    assert client.get("/admin/applications/acme/trajectories").status_code == 401
    _login(client)
    tok = client.post("/admin/applications/acme/tokens", json={}).json()["token"]
    _logout(client)
    assert client.get("/admin/applications/acme/trajectories",
                      headers=_bearer(tok)).status_code == 401


def test_reporting_does_not_touch_envelopes(client):
    """Read-only: listing and opening a trajectory writes nothing."""
    from sqlalchemy import func, select
    _setup(client)
    _envelope(client.app, "acme", K1, ["US_SSN"], -600)     # long expired
    _login(client)
    client.get("/admin/applications/acme/trajectories")
    client.get(f"/admin/applications/acme/trajectories/{K1}")

    async def count():
        async with client.app.state.db.session() as s:
            return (await s.execute(select(func.count()).select_from(TrajectoryEnvelope))).scalar()
    assert asyncio.run(count()) == 1


# --- fix round 1 ------------------------------------------------------------

def _set_mode(client, app_id, mode):
    r = client.put(f"/admin/applications/{app_id}/policy", json={"trajectory_mode": mode})
    assert r.status_code == 200, r.text


def test_detail_window_summarises_recent_calls(client):
    """I3: the detail takes the list's window, so a click-through from
    "last 24 hours" summarises those calls, not the trajectory's oldest."""
    _seed(client.app, [("old1", "acme", ANONYMOUS_KEY, 60 * 24 * 5, {}),
                       ("old2", "acme", ANONYMOUS_KEY, 60 * 24 * 4, {}),
                       ("new1", "acme", ANONYMOUS_KEY, 30, {})])
    _login(client)
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)).isoformat()
    body = client.get(f"/admin/applications/acme/trajectories/{ANONYMOUS_KEY}",
                      params={"since": since}).json()
    assert [c["request_id"] for c in body["calls"]] == ["new1"]
    assert body["summary"]["calls"] == 1 and body["since"] is not None
    whole = client.get(f"/admin/applications/acme/trajectories/{ANONYMOUS_KEY}").json()
    assert whole["summary"]["calls"] == 3


def test_sticky_envelope_reports_the_app_wide_union(client):
    """I2: under `sticky` a call inherits every live envelope of the app.
    Trajectory B's drawer must say so even though B's own key saw nothing."""
    _setup(client)
    _envelope(client.app, "acme", K1, ["US_SSN"], 60)
    _envelope(client.app, "hospital", K2, ["EMAIL_ADDRESS"], 60)  # other app: never
    _login(client)
    _set_mode(client, "acme", "sticky")
    env = client.get(f"/admin/applications/acme/trajectories/{K2}").json()["envelope"]
    assert env["trajectory_mode"] == "sticky" and env["inherit_scope"] == "application"
    assert env["next_call_inherits"] == ["US_SSN"]
    assert env["live_entity_types"] == []        # K2's own observations
    _set_mode(client, "acme", "header")
    env = client.get(f"/admin/applications/acme/trajectories/{K2}").json()["envelope"]
    assert env["inherit_scope"] == "key" and env["next_call_inherits"] == []
    env = client.get(f"/admin/applications/acme/trajectories/{K1}").json()["envelope"]
    assert env["next_call_inherits"] == ["US_SSN"]


def test_report_and_gate_read_the_same_envelope():
    """I2, pinned against enforcement: for every mode and every kind of call
    (an id whose key is stored, a fresh id, no id), what the report says a
    call inherits equals what `Trajectory.inherited` -- the gate's read --
    returns."""
    from app.policy.trajectory import (InMemoryTrajectoryStore, Trajectory,
                                       TRAJECTORY_MODES, inherited_types, trajectory_key)
    t0 = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)

    async def go():
        store = InMemoryTrajectoryStore()
        await store.add("app", trajectory_key("app", "seen"), frozenset({"US_SSN"}), t0)
        await store.add("app", ANONYMOUS_KEY, frozenset({"PERSON"}), t0)
        await store.add("other", trajectory_key("other", "seen"), frozenset({"IBAN_CODE"}), t0)
        out = []
        for mode in TRAJECTORY_MODES:
            for tid in ("seen", "fresh", None):
                h = Trajectory(store, "app", tid, "client" if tid else "none")
                gate = await h.inherited(mode, t0)
                # The report sees the stored key; `-` stands for a call with no id.
                stored = h.key
                report = await inherited_types(
                    store, "app", mode, None if stored == ANONYMOUS_KEY else stored, t0)
                out.append((mode, tid, gate, report))
        return out
    for mode, tid, gate, report in asyncio.run(go()):
        assert gate == report, (mode, tid)
