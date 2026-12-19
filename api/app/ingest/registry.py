import json
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import ATSSource, Company

_SEED_FILE = Path(__file__).parent.parent.parent / "companies.seed.json"


def seed_companies_if_empty(session: Session) -> int:
    """Upsert every company in companies.seed.json; returns how many rows were added or
    changed. Runs at the start of every scheduled refresh (app.ingest.schedule --once), which
    is how new companies reach production, and on API startup where SEED_ON_STARTUP allows it
    (local development; off on Render). A row whose name, careers_url and industry already
    match is left alone rather than rewritten: IS DISTINCT FROM, so NULLs compare as values."""
    data = json.loads(_SEED_FILE.read_text())
    changed = 0
    for entry in data:
        row = insert(Company).values(
            name=entry["name"],
            ats=ATSSource(entry["ats"]),
            slug=entry["slug"],
            careers_url=entry.get("careers_url"),
            industry=entry.get("industry"),
            active=entry.get("active", True),
        )
        stmt = row.on_conflict_do_update(
            constraint="companies_ats_slug_key",
            set_={
                "name": row.excluded.name,
                "careers_url": row.excluded.careers_url,
                "industry": row.excluded.industry,
                # "active" is deliberately NOT updated on conflict: this seed runs on
                # every refresh, and overwriting the flag would resurrect boards that
                # were deactivated at runtime (dead ATS boards, quarantined slugs).
                # The verify gate and manual ops own `active` for existing rows.
            },
            where=or_(
                Company.name.is_distinct_from(row.excluded.name),
                Company.careers_url.is_distinct_from(row.excluded.careers_url),
                Company.industry.is_distinct_from(row.excluded.industry),
            ),
        ).execution_options(preserve_rowcount=True)  # INSERT rowcounts are not kept by default
        changed += session.execute(stmt).rowcount
    session.commit()
    return changed


def load_active_companies(session: Session, stale_first: bool = False) -> list[Company]:
    stmt = select(Company).where(Company.active == True)
    if stale_first:
        # Stalest boards first (never-ingested → NULL sorts first), so a budget-limited
        # run refreshes the oldest data and the cursor advances via last_ingested_at.
        stmt = stmt.order_by(Company.last_ingested_at.asc().nulls_first())
    return list(session.execute(stmt).scalars())
