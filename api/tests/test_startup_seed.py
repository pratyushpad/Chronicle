"""Startup seeding (SEED_ON_STARTUP). On Render the API must not open a database connection
while it boots: the free instance spins down when idle, so every cold start, even one that
only serves /health, used to wake Neon for the 605-row registry seed. Locally an empty
database still gets its registry on startup, and an explicit SEED_ON_STARTUP always wins."""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import app.main as main

API_DIR = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "env, seeds",
    [
        ({}, True),  # local development: an empty database gets its registry
        ({"SEED_ON_STARTUP": "1"}, True),
        ({"SEED_ON_STARTUP": "0"}, False),
        ({"SEED_ON_STARTUP": "false"}, False),
        ({"RENDER": "true"}, False),  # Render sets RENDER on every service
        ({"RENDER": "true", "SEED_ON_STARTUP": "1"}, True),  # an explicit value wins
        ({"RENDER": "true", "SEED_ON_STARTUP": "maybe"}, False),  # unreadable: the default
    ],
    ids=["local-default", "on", "off", "false", "render-default", "render-on", "render-unreadable"],
)
def test_startup_seeds_only_where_seed_on_startup_allows(monkeypatch, env, seeds):
    for name in ("RENDER", "SEED_ON_STARTUP"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    calls = []

    def open_session():
        calls.append("session")
        return MagicMock()

    monkeypatch.setattr(main, "get_session", open_session)
    monkeypatch.setattr(main, "seed_companies_if_empty", lambda session: calls.append("seed"))

    with TestClient(main.app) as client:
        assert client.get("/health").status_code == 200

    assert calls == (["session", "seed"] if seeds else [])


# A fresh interpreter, so importing app.main (engine creation and every other module-level
# statement) is checked too, not only the lifespan. Both hooks raise and record: the
# lifespan swallows seed errors, so a raise alone could pass unnoticed.
_RENDER_BOOT = textwrap.dedent(
    """
    import json

    import psycopg2

    touched = []

    def refuse(what):
        def _refuse(*args, **kwargs):
            touched.append(what)
            raise RuntimeError(what + " during startup")
        return _refuse

    psycopg2.connect = refuse("psycopg2.connect")  # every SQLAlchemy engine connects through it

    import app.db
    import app.main
    from fastapi.testclient import TestClient

    app.db.SessionLocal = refuse("SessionLocal()")
    with TestClient(app.main.app) as client:
        health = client.get("/health").status_code
    print(json.dumps({"touched": touched, "health": health}))
    """
)


def test_render_boot_and_health_never_touch_the_database():
    env = {
        **os.environ,
        "RENDER": "true",
        # Empty reads as unset, and load_dotenv never overrides a variable that exists,
        # so a developer's api/.env cannot switch the seed on for this check.
        "SEED_ON_STARTUP": "",
        "DATABASE_URL": "postgresql+psycopg2://test:test@localhost:5432/test",
    }
    proc = subprocess.run(
        [sys.executable, "-c", _RENDER_BOOT],
        cwd=API_DIR, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    assert json.loads(proc.stdout.splitlines()[-1]) == {"touched": [], "health": 200}
