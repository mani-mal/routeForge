"""Trajectory-scoped policy envelope (B72, steps 1-2).

An agent's task is a sequence of model calls. RouteForge sees each call as its
own request, so a placement raised on one call (a detected identifier) used to
exist for that call only: a client that later sent a summary without the
identifier was routed as if nothing sensitive had happened.

The envelope remembers, per trajectory, the entity TYPES seen so far. The gate
adds them to what it detects in the current request before matching the
sensitivity rules, so whatever a matched rule sets -- placement, sensitivity,
risk class, verification -- is inherited by later calls.

    P_{t+1} = meet(P_t, classify(O_t))

It only tightens. Nothing lowers an envelope except expiry: a type stops
counting one lifetime after it was last DETECTED in a request of the
trajectory (an inherited type does not renew itself). It stores type names
and a hash, never text.

Per-app `trajectory_mode`:
  off     no envelope (the default; behaviour as before).
  header  calls carrying the same `x-routeforge-trajectory` id share one.
          A call with no id has no envelope.
  sticky  fail closed against a client that drops or changes its id: every
          call inherits what ANY of the app's live envelopes has seen.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import math
import re
from dataclasses import dataclass
from typing import Protocol

TRAJECTORY_MODES: tuple[str, ...] = ("off", "header", "sticky")
#: The envelope a `sticky` call with no usable id reads and writes.
ANONYMOUS_KEY = "-"
_ID_PAT = re.compile(r"[A-Za-z0-9._:\-]{1,128}")


def resolve_trajectory_mode(value) -> tuple[str, bool]:
    """`(mode, parsed)`. None = `off`. Anything unparseable denies to the
    protective end, `sticky`, and reports `parsed=False`."""
    if value is None:
        return "off", True
    if isinstance(value, str) and value in TRAJECTORY_MODES:
        return value, True
    return "sticky", False


def parse_trajectory_id(raw: str | None) -> tuple[str | None, str]:
    """`(id, source)` with source `client` | `none` | `invalid`. An invalid id
    is dropped, never guessed at: the call is then handled as one with no id,
    which `sticky` treats as restricted and `header` as unlinked."""
    if raw is None or raw == "":
        return None, "none"
    raw = raw.strip()
    if _ID_PAT.fullmatch(raw):
        return raw, "client"
    return None, "invalid"


def trajectory_key(app_id: str, trajectory_id: str | None) -> str:
    """The stored key: a hash scoped to the application, so two applications
    using the same id never share an envelope and the id itself is not kept."""
    if trajectory_id is None:
        return ANONYMOUS_KEY
    return hashlib.sha256(f"{app_id}\x00{trajectory_id}".encode()).hexdigest()[:32]


class TrajectoryStore(Protocol):
    async def read(self, app_id: str, key: str | None, now: dt.datetime) -> frozenset[str]:
        """Entity types of the live envelope `key`, or of every live envelope
        of the application when `key` is None."""

    async def add(self, app_id: str, key: str, types: frozenset[str],
                  now: dt.datetime) -> None:
        """Record that `types` were seen in envelope `key` at `now`."""


# An envelope is a set of APPEND-ONLY observations: each says "these types
# were seen in this trajectory, and count until `expires_at`". Reading unions
# the live ones. Nothing is ever updated in place, so two requests of one
# trajectory arriving together cannot overwrite each other -- the worst a race
# does is write the same observation twice, which a union does not notice.
#
# A new observation is skipped when a live one already covers the same types
# with at least half its lifetime left, so a long conversation writes about
# two rows per lifetime rather than one per call.

def _covered(rows, types: frozenset[str], now: dt.datetime, ttl: dt.timedelta) -> bool:
    fresh: set[str] = set()
    for row_types, expires in rows:
        if expires - now >= ttl / 2:
            fresh |= set(row_types)
    return types <= fresh


class InMemoryTrajectoryStore:
    """Single-process store for tests and the offline harness."""

    def __init__(self, ttl_seconds: float = 86400.0) -> None:
        self._ttl = dt.timedelta(seconds=ttl_seconds)
        self._rows: list[tuple[str, str, frozenset[str], dt.datetime]] = []

    async def read(self, app_id, key, now):
        out: set[str] = set()
        for a, k, types, expires in self._rows:
            if a == app_id and expires > now and (key is None or k == key):
                out |= types
        return frozenset(out)

    async def add(self, app_id, key, types, now):
        mine = [(t, e) for a, k, t, e in self._rows if a == app_id and k == key and e > now]
        if not _covered(mine, types, now, self._ttl):
            self._rows.append((app_id, key, frozenset(types), now + self._ttl))


class DbTrajectoryStore:
    """Envelopes in the deployment's own database, so every replica reads the
    same one. Inside the residency boundary by construction: it is the same
    database that holds the applications' policies."""

    def __init__(self, db, ttl_seconds: float = 86400.0) -> None:
        self._db = db
        self._ttl = dt.timedelta(seconds=ttl_seconds)

    async def _live(self, session, app_id, key, now):
        from sqlalchemy import select
        from app.apps.models import TrajectoryEnvelope
        q = select(TrajectoryEnvelope).where(
            TrajectoryEnvelope.application_id == app_id,
            TrajectoryEnvelope.expires_at > now)
        if key is not None:
            q = q.where(TrajectoryEnvelope.trajectory_key == key)
        return (await session.execute(q)).scalars().all()

    async def read(self, app_id, key, now):
        async with self._db.session() as s:
            rows = await self._live(s, app_id, key, now)
        out: set[str] = set()
        for r in rows:
            out |= set(r.entity_types or [])
        return frozenset(out)

    async def add(self, app_id, key, types, now):
        from app.apps.models import TrajectoryEnvelope
        async with self._db.session() as s:
            rows = await self._live(s, app_id, key, now)
            if _covered([(r.entity_types or [], _aware(r.expires_at)) for r in rows],
                        types, now, self._ttl):
                return
            s.add(TrajectoryEnvelope(
                application_id=app_id, trajectory_key=key,
                entity_types=sorted(types), updated_at=now,
                expires_at=now + self._ttl))
            await s.commit()


#: Rows one prune batch deletes, and batches one run may take (B72).
PRUNE_BATCH = 5000
PRUNE_MAX_BATCHES = 20
#: Default grace past `expires_at` before a row is deleted, absorbing clock
#: skew between replicas. `SP_TRAJECTORY_PRUNE_GRACE_HOURS` overrides it.
PRUNE_GRACE = dt.timedelta(hours=1)


#: The smallest grace the env var may set. Below it, a replica whose clock
#: lags the pruner's could lose a type a little early -- a loosening.
PRUNE_GRACE_MIN = dt.timedelta(minutes=5)


def prune_grace_from_env(raw: str | None) -> dt.timedelta:
    """The grace from `SP_TRAJECTORY_PRUNE_GRACE_HOURS`. Unset, unparseable,
    negative or non-finite falls back to the default (a negative grace would
    delete envelopes that are still live); a value below `PRUNE_GRACE_MIN`
    is raised to it."""
    if raw is None or raw.strip() == "":
        return PRUNE_GRACE
    try:
        hours = float(raw)
    except ValueError:
        return PRUNE_GRACE
    if not math.isfinite(hours) or hours < 0:
        return PRUNE_GRACE
    return max(dt.timedelta(hours=hours), PRUNE_GRACE_MIN)


async def prune_envelopes(session, now: dt.datetime | None = None, *,
                          grace: dt.timedelta = dt.timedelta(0),
                          limit: int | None = None) -> int:
    """Delete observations with `expires_at <= now - grace`, at most `limit`
    of them (caller commits). Returns rows deleted.

    Only rows that are already dead go: `read` and `add` ignore every row
    with `expires_at <= now`, and `grace >= 0`, so a deleted row could not
    have changed any decision. Idempotent, so every replica may run it."""
    from sqlalchemy import delete, select
    from app.apps.models import TrajectoryEnvelope
    if grace < dt.timedelta(0):
        raise ValueError("prune grace must not be negative")
    now = now or dt.datetime.now(dt.timezone.utc)
    dead = TrajectoryEnvelope.expires_at <= now - grace
    stmt = delete(TrajectoryEnvelope)
    if limit is None:
        stmt = stmt.where(dead)
    else:
        ids = (select(TrajectoryEnvelope.id).where(dead)
               .order_by(TrajectoryEnvelope.id).limit(limit))
        stmt = stmt.where(TrajectoryEnvelope.id.in_(ids))
    result = await session.execute(stmt.execution_options(synchronize_session=False))
    return result.rowcount


async def prune_expired_envelopes(db, *, now: dt.datetime | None = None,
                                  grace: dt.timedelta = PRUNE_GRACE,
                                  batch: int = PRUNE_BATCH,
                                  max_batches: int = PRUNE_MAX_BATCHES) -> int:
    """One prune run: bounded batches, each in its own short transaction, so
    a large backlog never holds one long lock. Stops at a short batch or after
    `max_batches` (the next run continues). Returns rows deleted."""
    now = now or dt.datetime.now(dt.timezone.utc)
    total = 0
    for _ in range(max_batches):
        async with db.session() as s:
            n = await prune_envelopes(s, now, grace=grace, limit=batch)
            await s.commit()
        total += n
        if n < batch:
            break
    return total


def _aware(ts: dt.datetime) -> dt.datetime:
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=dt.timezone.utc)


def inheritance_scope(mode: str, key: str | None) -> tuple[str, str | None]:
    """Which envelope a call reads, from the app's compiled mode and the
    stored key of the call's id (None = the call carries no usable id):

    - `("none", None)`         nothing is inherited (`off`; `header`, no id);
    - `("application", None)`  the union of ALL the app's live envelopes (`sticky`);
    - `("key", key)`           that one envelope (`header` with an id).

    The single source for both the gate's read (`Trajectory.inherited`) and
    the admin report of what a call would inherit, so they cannot disagree."""
    if mode == "off":
        return "none", None
    if mode == "sticky":
        return "application", None
    if key is None:                     # header mode, unlinked call
        return "none", None
    return "key", key


async def inherited_types(store: TrajectoryStore, app_id: str, mode: str,
                          key: str | None, now: dt.datetime | None = None) -> frozenset[str]:
    """The entity types a call of `app_id` inherits at `now` (see
    `inheritance_scope`)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    scope, read_key = inheritance_scope(mode, key)
    if scope == "none":
        return frozenset()
    return await store.read(app_id, read_key, now)


@dataclass(frozen=True)
class Trajectory:
    """One request's handle on its envelope: what the route parsed off the
    request, plus the store. The pipeline calls `inherited` before the gate
    and `observe` after it, inside the gate's fail-closed block -- a store
    that cannot be read or written rejects the request."""

    store: TrajectoryStore
    app_id: str
    trajectory_id: str | None
    source: str

    @property
    def key(self) -> str:
        return trajectory_key(self.app_id, self.trajectory_id)

    def recorded_key(self, mode: str) -> str | None:
        """What goes on the outcome row: the key of the envelope this request
        wrote to -- the hashed id, or the anonymous key for a `sticky` call
        with no usable id -- and None when no envelope was in use."""
        if mode == "off" or (mode == "header" and self.trajectory_id is None):
            return None
        return self.key

    async def inherited(self, mode: str, now: dt.datetime | None = None) -> frozenset[str]:
        key = self.key if self.trajectory_id is not None else None
        return await inherited_types(self.store, self.app_id, mode, key, now)

    async def observe(self, mode: str, types, now: dt.datetime | None = None) -> None:
        """`types` are the entity types detected in THIS request's own text,
        never the inherited ones: writing those back would let an envelope
        renew itself forever."""
        types = frozenset(types)
        if mode == "off" or not types:
            return
        if mode == "header" and self.trajectory_id is None:
            return
        await self.store.add(self.app_id, self.key, types,
                             now or dt.datetime.now(dt.timezone.utc))
