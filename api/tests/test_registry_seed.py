"""The registry seed (companies.seed.json into companies) runs at the start of every daily
refresh, so it must leave unchanged rows alone instead of rewriting all ~600 each time: ON
CONFLICT ... DO UPDATE only WHERE an incoming value IS DISTINCT FROM the stored one. That is
NULL-safe, which matters because most entries have no careers_url and NULL <> NULL is never
true. `active` is never overwritten on conflict (runtime deactivations stick).

The database test runs against TEST_DATABASE_URL and skips without it."""
import json
from types import SimpleNamespace

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import engine
from app.ingest import registry


def _use_seed(monkeypatch, tmp_path, entries):
    path = tmp_path / "companies.seed.json"
    path.write_text(json.dumps(entries))
    monkeypatch.setattr(registry, "_SEED_FILE", path)
    return path


class _RecordingSession:
    def __init__(self):
        self.statements = []

    def execute(self, stmt):
        self.statements.append(stmt)
        return SimpleNamespace(rowcount=0)

    def commit(self):
        pass


def test_upsert_updates_a_row_only_when_an_incoming_value_is_distinct(monkeypatch, tmp_path):
    _use_seed(monkeypatch, tmp_path, [
        {"name": "Acme", "ats": "greenhouse", "slug": "acme", "careers_url": None, "industry": None},
    ])
    session = _RecordingSession()
    registry.seed_companies_if_empty(session)

    (stmt,) = session.statements
    # Compiled the way production runs it (the app's psycopg2 engine). The ORM appends
    # RETURNING companies.id for the primary key; that part is not under test.
    sql = " ".join(str(stmt.compile(dialect=engine.dialect)).split()).split(" RETURNING ")[0]
    head, _, where = sql.partition(" WHERE ")
    insert_part, _, set_clause = head.partition(" ON CONFLICT ON CONSTRAINT companies_ats_slug_key DO UPDATE SET ")
    assert set_clause, sql
    assert sorted(a.split(" = ")[0] for a in set_clause.split(", ")) == ["careers_url", "industry", "name"]
    assert set(where.split(" OR ")) == {
        "companies.name IS DISTINCT FROM excluded.name",
        "companies.careers_url IS DISTINCT FROM excluded.careers_url",
        "companies.industry IS DISTINCT FROM excluded.industry",
    }, sql


def _rows(conn) -> dict:
    """slug -> (ctid, name, careers_url, industry, active). An UPDATE writes a new row
    version, which moves ctid even inside one transaction; a skipped one leaves it."""
    result = conn.execute(text(
        "SELECT slug, ctid::text, name, careers_url, industry, active FROM companies "
        "WHERE slug LIKE 'seedtest-%'"
    ))
    return {row[0]: tuple(row[1:]) for row in result}


def test_reseed_rewrites_only_changed_rows_and_keeps_active(pg_engine, monkeypatch, tmp_path):
    entries = [
        {"name": "Seed Test A", "ats": "greenhouse", "slug": "seedtest-a", "careers_url": None, "industry": None},
        {"name": "Seed Test B", "ats": "lever", "slug": "seedtest-b",
         "careers_url": "https://b.example/careers", "industry": "AI"},
    ]
    seed = _use_seed(monkeypatch, tmp_path, entries)
    with pg_engine.connect() as conn:
        outer = conn.begin()
        try:
            session = Session(bind=conn)
            session.commit = session.flush  # hermetic: the outer transaction is rolled back
            assert registry.seed_companies_if_empty(session) == 2
            inserted = _rows(conn)
            assert len(inserted) == 2

            # The daily case: an identical file rewrites nothing, NULL columns included.
            assert registry.seed_companies_if_empty(session) == 0
            assert _rows(conn) == inserted

            # A board deactivated at runtime, then a NULL -> value and a value -> NULL change.
            conn.execute(text("UPDATE companies SET active = false WHERE slug = 'seedtest-b'"))
            before = _rows(conn)
            entries[0]["industry"] = "Fintech"
            entries[1]["careers_url"] = None
            seed.write_text(json.dumps(entries))
            assert registry.seed_companies_if_empty(session) == 2
            after = _rows(conn)
            assert after["seedtest-a"][0] != before["seedtest-a"][0]
            assert after["seedtest-b"][0] != before["seedtest-b"][0]
            assert {slug: row[1:] for slug, row in after.items()} == {
                "seedtest-a": ("Seed Test A", None, "Fintech", True),
                "seedtest-b": ("Seed Test B", None, "AI", False),  # still deactivated
            }
        finally:
            outer.rollback()
