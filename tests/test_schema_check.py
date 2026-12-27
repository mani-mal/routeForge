"""B62: boot-time ORM-vs-live-DB column check (log + /health, never blocks boot)."""
import logging
import sqlite3

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from app.apps.models import Base
from app.main import create_app


def _db_file(tmp_path, monkeypatch, drop: str | None = None) -> None:
    path = tmp_path / "rf.db"
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    eng.dispose()
    if drop:
        table, col = drop.split(".")
        con = sqlite3.connect(path)
        con.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
        con.commit()
        con.close()
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")


def test_missing_column_is_logged_and_exposed(tmp_path, monkeypatch, caplog):
    _db_file(tmp_path, monkeypatch, drop="routing_outcomes.routing_tokens")
    caplog.set_level(logging.ERROR, logger="serving.schema")
    with TestClient(create_app()) as c:
        body = c.get("/health").json()
    assert body["status"] == "ok"
    assert body["schema_missing"] == ["routing_outcomes.routing_tokens"]
    recs = [r for r in caplog.records if r.name == "serving.schema"]
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR
    msg = recs[0].getMessage()
    assert "routing_outcomes.routing_tokens" in msg
    assert "scripts/migrate_app_policies.py" in msg


def test_complete_schema_is_empty(tmp_path, monkeypatch, caplog):
    _db_file(tmp_path, monkeypatch)
    caplog.set_level(logging.WARNING, logger="serving.schema")
    with TestClient(create_app()) as c:
        assert c.get("/health").json()["schema_missing"] == []
    assert not [r for r in caplog.records if r.name == "serving.schema"]


def test_check_error_warns_and_does_not_block_boot(monkeypatch, caplog):
    async def boom(engine):
        raise RuntimeError("nope")
    monkeypatch.setattr("app.main.missing_schema_columns", boom)
    caplog.set_level(logging.WARNING, logger="serving.schema")
    with TestClient(create_app()) as c:
        assert c.get("/health").json()["schema_missing"] is None  # did not run
    assert any(r.levelno == logging.WARNING for r in caplog.records
               if r.name == "serving.schema")



# --------------------------------------------------------------------------- #
# B127: a column that exists but is narrower than the ORM declares
# --------------------------------------------------------------------------- #
def _migration_script():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "scripts" / "migrate_app_policies.py"
    spec = importlib.util.spec_from_file_location("migrate_app_policies", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_widened_columns_match_the_migration_widen_list():
    """The app's schema check and the migration script name the same columns,
    and the script widens each to exactly the ORM's declared width."""
    from app.apps.db import WIDENED_COLUMNS
    widen = _migration_script().WIDEN
    assert {(t, c) for t, c, _ in widen} == set(WIDENED_COLUMNS)
    for table, column, length in widen:
        assert Base.metadata.tables[table].c[column].type.length == length


def test_too_narrow_comparison():
    from app.apps.db import too_narrow_columns
    declared = {("routing_outcomes", "status"): 32, ("t", "c"): 16}
    live = {("routing_outcomes", "status"): 20,   # too narrow
            ("t", "c"): None}                       # unbounded: fine
    assert too_narrow_columns(declared, live) == ["routing_outcomes.status"]
    assert too_narrow_columns(declared, {("routing_outcomes", "status"): 32}) == []
    assert too_narrow_columns(declared, {("routing_outcomes", "status"): 64}) == []
    # Absent table/column: not "too narrow" (schema_missing reports a column).
    assert too_narrow_columns(declared, {}) == []


def _narrow_status_db(tmp_path) -> str:
    """A DB whose routing_outcomes.status is the pre-guard VARCHAR(20)."""
    path = tmp_path / "rf.db"
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    eng.dispose()
    con = sqlite3.connect(path)
    cols = [r[1] for r in con.execute("PRAGMA table_info(routing_outcomes)")]
    ddl = con.execute("SELECT sql FROM sqlite_master WHERE name='routing_outcomes'"
                      ).fetchone()[0]
    assert "status VARCHAR(32)" in ddl
    # The rebuild drops the table's indexes with ro_old: re-create them, so
    # only the narrow column differs from a migrated database.
    idx_ddl = [r[0] for r in con.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='routing_outcomes' "
        "AND sql IS NOT NULL")]
    con.execute("ALTER TABLE routing_outcomes RENAME TO ro_old")
    con.execute(ddl.replace("status VARCHAR(32)", "status VARCHAR(20)"))
    con.execute(f"INSERT INTO routing_outcomes SELECT {', '.join(cols)} FROM ro_old")
    con.execute("DROP TABLE ro_old")
    for stmt in idx_ddl:
        con.execute(stmt)
    con.commit()
    con.close()
    return str(path)


def test_live_widths_are_read_from_the_database(tmp_path):
    """The inspection half, on a real (SQLite) DB: it reads the declared
    VARCHAR width back. The dialect gate is separate (next test)."""
    from app.apps.db import _too_narrow_sync
    path = _narrow_status_db(tmp_path)
    eng = create_engine(f"sqlite:///{path}")
    with eng.connect() as conn:
        assert _too_narrow_sync(conn, enforced_only=False) == ["routing_outcomes.status"]
        # SQLite does not enforce VARCHAR lengths: nothing to report there.
        assert _too_narrow_sync(conn) == []
    eng.dispose()


def test_health_reports_schema_too_narrow(tmp_path, monkeypatch, caplog):
    """/health carries the field; on an enforcing dialect a narrow column is
    named and logged once, like a missing one."""
    path = _narrow_status_db(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr("app.apps.db._enforces_varchar_length", lambda dialect: True)
    caplog.set_level(logging.ERROR, logger="serving.schema")
    with TestClient(create_app()) as c:
        body = c.get("/health").json()
    assert body["schema_missing"] == []
    assert body["schema_too_narrow"] == ["routing_outcomes.status"]
    msgs = [r.getMessage() for r in caplog.records if r.name == "serving.schema"]
    assert len(msgs) == 1 and "routing_outcomes.status" in msgs[0]
    assert "scripts/migrate_app_policies.py" in msgs[0]


def test_health_schema_too_narrow_empty_on_a_current_schema(tmp_path, monkeypatch):
    _db_file(tmp_path, monkeypatch)
    with TestClient(create_app()) as c:
        assert c.get("/health").json()["schema_too_narrow"] == []


def test_unmigrated_usage_reason_column_is_reported_missing(tmp_path, monkeypatch):
    """Deploy gate (B135): an image rolled before the migration cannot write
    usage rows (the ORM names `reason` on every insert, the failure is
    swallowed, so the daily budget fails open). /health must say so."""
    _db_file(tmp_path, monkeypatch, drop="usage_records.reason")
    with TestClient(create_app()) as c:
        assert "usage_records.reason" in c.get("/health").json()["schema_missing"]


def test_health_names_the_admission_ledger_charged_at_column_when_missing(tmp_path):
    """B59 fix wave: a DB whose admission_leases predates `charged_at` is
    reported by the generic ORM-vs-live check (and so by /health)."""
    import asyncio
    import sqlite3

    from app.apps.db import Database, missing_schema_columns

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute('CREATE TABLE admission_leases (request_id, application_id, admitted_at, '
                'tokens, lease_until, released_at, replica_id)')
    con.commit()
    con.close()

    async def go():
        db = Database(url=f"sqlite+aiosqlite:///{path}")
        await db.ensure_ready()
        try:
            return await missing_schema_columns(db.engine)
        finally:
            await db.dispose()
    assert "admission_leases.charged_at" in asyncio.run(go())


def test_migrated_indexes_mirror_the_script():
    """B72 step 4 fix round 1: the post-release index list is mirrored in
    app/apps/db.py so /health can report one that a deploy never created."""
    from app.apps.db import MIGRATED_INDEXES
    script = _migration_script().INDEXES
    assert {(t, n) for n, t, _c in script} == set(MIGRATED_INDEXES)


def test_missing_post_release_index_is_reported(tmp_path):
    """A routing_outcomes table created before `ix_routing_outcomes_app_ts`
    (create_all never adds an index to an existing table) shows up in
    `schema_missing` by name; a fresh database reports nothing."""
    import asyncio
    import sqlite3

    from app.apps.db import Database, missing_schema_columns

    async def check(path):
        db = Database(url=f"sqlite+aiosqlite:///{path}")
        await db.ensure_ready()
        try:
            return await missing_schema_columns(db.engine)
        finally:
            await db.dispose()

    fresh = tmp_path / "fresh.db"
    assert asyncio.run(check(fresh)) == []
    con = sqlite3.connect(fresh)
    con.execute("DROP INDEX ix_routing_outcomes_app_ts")
    con.commit()
    con.close()
    assert asyncio.run(check(fresh)) == ["routing_outcomes.ix_routing_outcomes_app_ts"]
