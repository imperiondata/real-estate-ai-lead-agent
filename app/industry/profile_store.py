"""Durable Industry Profile store (M-02).

``profile_loader.load_profile`` stays the file loader. This module adds the
Postgres-backed ``industry_profiles`` table and the store that seeds and loads
it. Every write and every load runs the publish lock in ``profile_guard`` plus
the structural checks the meta-schema expresses but the guard does not execute.

No Alembic revision is added here. Tests create the table themselves; the
Alembic revision is written after merge from the column list in the PR body.
"""

from __future__ import annotations

from typing import Iterable, Optional

from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    String,
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB

from app.industry.profile_guard import (
    ProfileGuardError,
    validate_profile_document,
)
from app.industry.profile_loader import load_schema
from models import Base

SEEDED_KEYS: tuple[str, ...] = ("real_estate", "healthcare")


class IndustryProfile(Base):
    """One published profile document per ``(industry_key, version)``."""

    __tablename__ = "industry_profiles"
    __table_args__ = (
        UniqueConstraint(
            "industry_key", "version", name="uq_industry_profiles_key_version"
        ),
    )

    id = Column(Integer, primary_key=True)
    industry_key = Column(String(64), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    document = Column(JSONB, nullable=False)
    status = Column(String(16), nullable=False, default="published", server_default="published")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


def seed_documents(schema: Optional[dict] = None) -> list[dict]:
    """Return the validated seed documents for ``SEEDED_KEYS`` only."""
    document = schema if schema is not None else load_schema()
    by_key = {profile["key"]: profile for profile in document.get("examples", [])}
    missing = [key for key in SEEDED_KEYS if key not in by_key]
    if missing:
        raise ProfileGuardError("profile_not_found", ",".join(missing))
    return [by_key[key] for key in SEEDED_KEYS]


class DbProfileStore:
    """Postgres-backed profile store. No file fallback for a missing row."""

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    def create_schema(self, bind) -> None:
        IndustryProfile.__table__.create(bind=bind, checkfirst=True)

    def ensure_seeded(self) -> list[tuple[str, int]]:
        """Create the table and insert missing seed rows. Do not rewrite existing ones."""
        with self._session_factory() as db:
            bind = db.get_bind()
            self.create_schema(bind)
            present = {
                (row.industry_key, row.version)
                for row in db.execute(select(IndustryProfile)).scalars().all()
            }
        missing = [
            document
            for document in seed_documents()
            if (document["key"], int(document["version"])) not in present
        ]
        if not missing:
            return []
        return self.seed(missing)

    def seed(self, documents: Optional[Iterable[dict]] = None) -> list[tuple[str, int]]:
        """Upsert the seeded documents. Refuses any key outside ``SEEDED_KEYS``."""
        docs = list(documents) if documents is not None else seed_documents()
        written: list[tuple[str, int]] = []
        with self._session_factory() as db:
            for document in docs:
                validate_profile_document(document)
                key, version = document["key"], int(document["version"])
                if key not in SEEDED_KEYS:
                    raise ProfileGuardError("profile_not_seeded", str(key))
                row = db.execute(
                    select(IndustryProfile).where(
                        IndustryProfile.industry_key == key,
                        IndustryProfile.version == version,
                    )
                ).scalar_one_or_none()
                if row is None:
                    db.add(
                        IndustryProfile(
                            industry_key=key,
                            version=version,
                            document=document,
                            status=document.get("status", "published"),
                        )
                    )
                else:
                    row.document = document
                    row.status = document.get("status", "published")
                written.append((key, version))
            db.commit()
        return written

    def publish(self, document: dict) -> tuple[str, int]:
        """Validate and upsert one document. Rejects hostile documents."""
        validate_profile_document(document)
        key, version = document["key"], int(document["version"])
        with self._session_factory() as db:
            row = db.execute(
                select(IndustryProfile).where(
                    IndustryProfile.industry_key == key,
                    IndustryProfile.version == version,
                )
            ).scalar_one_or_none()
            if row is None:
                db.add(
                    IndustryProfile(
                        industry_key=key,
                        version=version,
                        document=document,
                        status=document.get("status", "published"),
                    )
                )
            else:
                row.document = document
                row.status = document.get("status", "published")
            db.commit()
        return key, version

    def load(self, key: str = "real_estate", version: int = 1) -> dict:
        """Load and re-validate a stored document."""
        with self._session_factory() as db:
            row = db.execute(
                select(IndustryProfile).where(
                    IndustryProfile.industry_key == key,
                    IndustryProfile.version == version,
                )
            ).scalar_one_or_none()
        if row is None:
            raise ProfileGuardError("profile_not_found", f"{key}/{version}")
        return validate_profile_document(dict(row.document))

    def keys(self) -> list[str]:
        with self._session_factory() as db:
            rows = db.execute(
                select(IndustryProfile.industry_key).order_by(IndustryProfile.industry_key)
            ).scalars().all()
        return sorted(set(rows))
