"""M-02: durable Industry Profile store on throwaway Postgres.

Creates ``v2_profile_store`` on 127.0.0.1, creates the table itself, seeds,
loads, and drops the database. Never touches ``realestate_db``. Skips with an
explicit reason when local Postgres is down; a SQLite run is not proof.
"""

from __future__ import annotations

import copy
import json
import os
from urllib.parse import urlparse

import pytest

psycopg2 = pytest.importorskip("psycopg2")

from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.industry.profile_guard import ProfileGuardError, validate_profile_document
from app.industry.profile_loader import load_profile, load_schema
from app.industry.profile_store import (
    SEEDED_KEYS,
    DbProfileStore,
    seed_documents,
)
from app.migration.app_dual_write import assert_loopback_isolated_dsn

ADMIN_DSN = os.environ.get(
    "V2_PROFILE_STORE_ADMIN_DSN",
    "postgresql://realestate:localpass@127.0.0.1:5432/postgres",
)
DRILL_DB = "v2_profile_store"
DRILL_DSN = f"postgresql://realestate:localpass@127.0.0.1:5432/{DRILL_DB}"


def _refuse_wrong_database(dsn: str) -> None:
    assert_loopback_isolated_dsn(dsn)
    database = urlparse(dsn).path.lstrip("/")
    assert database == DRILL_DB, f"refusing database {database}"


def _admin():
    assert_loopback_isolated_dsn(ADMIN_DSN)
    return psycopg2.connect(ADMIN_DSN)


def _drop_database() -> None:
    conn = _admin()
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{DRILL_DB}" WITH (FORCE)')
    finally:
        conn.close()


def _create_database() -> None:
    conn = _admin()
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{DRILL_DB}" WITH (FORCE)')
            cur.execute(f'CREATE DATABASE "{DRILL_DB}"')
    finally:
        conn.close()


@pytest.fixture(scope="module")
def store_env():
    _refuse_wrong_database(DRILL_DSN)
    try:
        _create_database()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Postgres not reachable at 127.0.0.1:5432: {exc}")

    engine = create_engine(
        DRILL_DSN.replace("postgresql://", "postgresql+psycopg2://", 1)
    )
    store = DbProfileStore(sessionmaker(bind=engine))
    store.create_schema(engine)
    try:
        yield engine, store
    finally:
        engine.dispose()
        _drop_database()


def test_file_loader_still_works_without_a_database():
    profile = load_profile("real_estate", 1)
    assert profile["key"] == "real_estate"
    assert profile["booking_min_score"] == 82


def test_seed_writes_real_estate_and_healthcare_only(store_env):
    engine, store = store_env
    written = store.seed()
    assert written == [("real_estate", 1), ("healthcare", 1)]
    assert set(store.keys()) == set(SEEDED_KEYS)
    with engine.connect() as conn:
        count = conn.execute(text("SELECT count(*) FROM industry_profiles")).scalar()
    assert count == 2

    real_estate = store.load("real_estate", 1)
    healthcare = store.load("healthcare", 1)
    assert real_estate["booking_min_score"] == 82
    assert healthcare["booking_min_score"] == 76


def test_unsupported_industry_cannot_be_seeded(store_env):
    _, store = store_env
    hostile = copy.deepcopy(load_profile("healthcare", 1))
    hostile["key"] = "hospitality"
    with pytest.raises(ProfileGuardError) as excinfo:
        store.seed([hostile])
    assert excinfo.value.code == "profile_not_seeded"


def test_hostile_document_is_rejected_on_write_and_load(store_env):
    engine, store = store_env
    hostile = copy.deepcopy(load_profile("real_estate", 1))
    hostile["qualification_schema"]["properties"]["tenant_id"] = {"type": "integer"}
    with pytest.raises(ProfileGuardError) as excinfo:
        store.publish(hostile)
    assert excinfo.value.code == "forbidden_path"

    for token, value in (
        ("tenant_id", 1),
        ("api_key_hash", "x"),
        ("rls", True),
    ):
        document = copy.deepcopy(load_profile("real_estate", 1))
        document["scoring_rules"]["manual_review"][token] = value
        with pytest.raises(ProfileGuardError):
            validate_profile_document(document)

    # A row written behind the store is still rejected on load.
    bad = copy.deepcopy(load_profile("real_estate", 1))
    bad["dashboard_config"]["filters"].append("api_key_hash")
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE industry_profiles SET document = CAST(:doc AS jsonb) "
                "WHERE industry_key = 'real_estate' AND version = 1"
            ),
            {"doc": json.dumps(bad)},
        )
    with pytest.raises(ProfileGuardError) as excinfo:
        store.load("real_estate", 1)
    assert excinfo.value.code in {"forbidden_path", "forbidden_value"}

    # Restore the clean document for the remaining tests.
    store.seed()


def test_unique_key_version_and_republish_is_idempotent(store_env):
    engine, store = store_env
    store.seed()
    store.seed()
    with engine.connect() as conn:
        count = conn.execute(
            text(
                "SELECT count(*) FROM industry_profiles "
                "WHERE industry_key = 'real_estate' AND version = 1"
            )
        ).scalar()
    assert count == 1

    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO industry_profiles (industry_key, version, document) "
                    "VALUES ('real_estate', 1, CAST('{}' AS jsonb))"
                )
            )


def test_healthcare_differs_from_real_estate_on_every_axis():
    schema = load_schema()
    examples = {profile["key"]: profile for profile in schema["examples"]}
    real_estate = examples["real_estate"]
    healthcare = examples["healthcare"]

    re_booking = set(real_estate["qualification_schema"]["required_for_booking"])
    hc_booking = set(healthcare["qualification_schema"]["required_for_booking"])
    assert re_booking.isdisjoint(hc_booking)
    assert {"visit_date", "property_type", "location", "budget"}.isdisjoint(hc_booking)
    assert hc_booking == {"test_type", "center", "preferred_date"}

    assert healthcare["base_ai_prompt"] != real_estate["base_ai_prompt"]
    assert (
        healthcare["scoring_rules"]["temperature"]
        != real_estate["scoring_rules"]["temperature"]
    )
    assert (
        {stage["key"] for stage in healthcare["pipeline_stages"]}
        .isdisjoint({stage["key"] for stage in real_estate["pipeline_stages"]})
    )
    assert (
        healthcare["scoring_rules"]["budget_alignment"]["pricing_mode"]
        != real_estate["scoring_rules"]["budget_alignment"].get("pricing_mode")
    )
    assert (
        set(healthcare["dashboard_config"]["card_fields"])
        != set(real_estate["dashboard_config"]["card_fields"])
    )
    assert (
        healthcare["scoring_rules"]["followup"]
        != real_estate["scoring_rules"]["followup"]
    )
    assert healthcare["booking_min_score"] != real_estate["booking_min_score"]


def test_request_path_reads_the_table_and_does_not_rewrite_it(store_env):
    engine, store = store_env
    store.ensure_seeded()
    from app.industry.profile_store import IndustryProfile
    from app.industry.tenant_profile import resolve_for_request

    class _Session:
        def __init__(self, bind):
            self._bind = bind

        def get_bind(self):
            return self._bind

    class _Client:
        def __init__(self, settings):
            self.settings = settings

    session = _Session(engine)
    loaded = resolve_for_request(
        session, _Client({"industry_profile": {"key": "healthcare", "version": 1}})
    )
    assert loaded["key"] == "healthcare"
    assert loaded["booking_min_score"] == 76

    with sessionmaker(bind=engine)() as db:
        row = db.execute(
            select(IndustryProfile).where(IndustryProfile.industry_key == "healthcare")
        ).scalar_one()
        document = dict(row.document)
        document["booking_min_score"] = 77
        row.document = document
        db.commit()

    again = resolve_for_request(
        session, _Client({"industry_profile": {"key": "healthcare", "version": 1}})
    )
    assert again["booking_min_score"] == 77

    with pytest.raises(ProfileGuardError):
        resolve_for_request(
            session, _Client({"industry_profile": {"key": "hospitality", "version": 1}})
        )

    with sessionmaker(bind=engine)() as db:
        row = db.execute(
            select(IndustryProfile).where(IndustryProfile.industry_key == "healthcare")
        ).scalar_one()
        document = dict(row.document)
        document["booking_min_score"] = 76
        row.document = document
        db.commit()


def test_booking_min_score_is_not_overridable():
    schema = load_schema()
    for profile in schema["examples"]:
        allowed = profile["overrides"]["allowed"]
        assert "booking_min_score" not in allowed, profile["key"]


def test_seed_documents_are_validated():
    documents = seed_documents()
    assert [doc["key"] for doc in documents] == list(SEEDED_KEYS)
    for document in documents:
        validate_profile_document(document)
