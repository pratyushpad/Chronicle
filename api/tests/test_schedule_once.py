"""The one-shot refresh (GitHub Actions) must not start while another run is in flight
(the same rule POST /admin/ingest applies), seeds the company registry before it ingests
(the only path that brings new companies.seed.json entries to production, since the API on
Render no longer seeds at boot), passes its budget through, and stamps a crash on the run
row instead of leaving it open."""
import asyncio
import logging
from unittest.mock import MagicMock

import pytest

from app.ingest import registry, runlock, schedule


def _wire(monkeypatch, running, calls, run_ingest=None, seed=None):
    async def fake_run_ingest(session, budget_seconds=None):
        calls.append(("ingest", budget_seconds))
        return MagicMock(id=159, finished_at=None)

    def fake_seed(session):
        calls.append(("seed",))
        return 0

    monkeypatch.setattr(schedule, "get_session", lambda: MagicMock())
    monkeypatch.setattr(runlock, "open_run", lambda session: running)
    monkeypatch.setattr(runlock, "close_crashed_run", lambda exc: calls.append(("crashed", str(exc))))
    monkeypatch.setattr(registry, "seed_companies_if_empty", seed or fake_seed)
    monkeypatch.setattr(schedule, "run_ingest", run_ingest or fake_run_ingest)
    monkeypatch.setattr(schedule, "_refresh_embeddings", lambda: calls.append(("embed",)))


def test_once_skips_while_another_run_is_open(monkeypatch, capsys):
    calls = []
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _wire(monkeypatch, MagicMock(id=158), calls)
    asyncio.run(schedule._once())
    assert calls == []  # not even the seed: the run in flight owns the database
    assert "::warning::ingest run 158 is still in progress" in capsys.readouterr().out


def test_once_seeds_the_registry_then_refreshes_with_its_budget_then_embeds(monkeypatch):
    calls = []
    _wire(monkeypatch, None, calls)
    asyncio.run(schedule._once(4200))
    assert calls == [("seed",), ("ingest", 4200), ("embed",)]


def test_once_logs_how_many_companies_the_seed_changed(monkeypatch, caplog):
    _wire(monkeypatch, None, [], seed=lambda session: 3)
    with caplog.at_level(logging.INFO, logger=schedule.log.name):
        asyncio.run(schedule._once())
    seed_logs = [r for r in caplog.records if r.getMessage().startswith("registry seed")]
    assert [r.args for r in seed_logs] == [(3,)]


def test_a_crash_is_stamped_on_the_run_row(monkeypatch):
    calls = []

    async def boom(session, budget_seconds=None):
        raise RuntimeError("board fetch exploded")

    _wire(monkeypatch, None, calls, run_ingest=boom)
    with pytest.raises(RuntimeError):
        asyncio.run(schedule._once())
    assert calls == [("seed",), ("crashed", "board fetch exploded")]


def test_a_failed_seed_fails_the_refresh_before_any_run_row_exists(monkeypatch):
    calls = []

    def bad_seed(session):
        raise ValueError("'workday' is not a valid ATSSource")

    _wire(monkeypatch, None, calls, seed=bad_seed)
    with pytest.raises(ValueError):
        asyncio.run(schedule._once())
    # No ingest, and no crash stamp: the newest open run row, if any, is not this run's.
    assert calls == []
