"""M-06: budget alignment reads only the tenant catalog.

Throwaway ``v2_catalog_pricing`` on 127.0.0.1. The engine must not fall back to
a bundled Pune price table: with no matching row the status is ``unknown`` for
any city, including Pune.
"""

from __future__ import annotations

import inspect
import os
from urllib.parse import urlparse

import pytest

psycopg2 = pytest.importorskip("psycopg2")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.intelligence import budget_alignment
from app.intelligence.budget_alignment import (
    evaluate_budget_alignment,
    lookup_catalog_price,
)
from app.migration.app_dual_write import assert_loopback_isolated_dsn
from models import Client, InventoryUnit, PricingRule

ADMIN_DSN = os.environ.get(
    "V2_CATALOG_PRICING_ADMIN_DSN",
    "postgresql://realestate:localpass@127.0.0.1:5432/postgres",
)
DRILL_DB = "v2_catalog_pricing"
DRILL_DSN = f"postgresql://realestate:localpass@127.0.0.1:5432/{DRILL_DB}"


def _refuse_wrong_database(dsn: str) -> None:
    assert_loopback_isolated_dsn(dsn)
    assert urlparse(dsn).path.lstrip("/") == DRILL_DB


def _admin():
    assert_loopback_isolated_dsn(ADMIN_DSN)
    return psycopg2.connect(ADMIN_DSN)


def _recreate_database() -> None:
    conn = _admin()
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{DRILL_DB}" WITH (FORCE)')
            cur.execute(f'CREATE DATABASE "{DRILL_DB}"')
    finally:
        conn.close()


@pytest.fixture(scope="module")
def catalog():
    _refuse_wrong_database(DRILL_DSN)
    try:
        _recreate_database()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Postgres not reachable at 127.0.0.1:5432: {exc}")

    engine = create_engine(
        DRILL_DSN.replace("postgresql://", "postgresql+psycopg2://", 1)
    )
    tables = [Client.__table__, InventoryUnit.__table__, PricingRule.__table__]
    for table in tables:
        table.create(bind=engine, checkfirst=True)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add(
            Client(
                id=1,
                company_name="Catalog Tenant",
                email="catalog@revenueos.local",
                hashed_password="x",
                api_key="catalog-key",
                is_active=True,
            )
        )
        db.commit()
    try:
        yield engine, Session
    finally:
        engine.dispose()
        conn = _admin()
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(f'DROP DATABASE IF EXISTS "{DRILL_DB}" WITH (FORCE)')
        finally:
            conn.close()


def _add_rule(db, location="Pune, Wakad", bhk="2BHK", price=8_000_000, tenant_id=None):
    db.add(
        PricingRule(
            client_id=1,
            tenant_id=tenant_id,
            location=location,
            bhk=bhk,
            min_budget=price,
            max_budget=price,
            list_price=price,
        )
    )
    db.commit()


def test_no_database_means_unknown():
    assert lookup_catalog_price(
        None, client_id=1, location="Pune, Wakad", property_type="2BHK"
    ) is None
    result = evaluate_budget_alignment("80L", "Pune, Wakad", "2BHK")
    assert result["alignment_status"] == "unknown"


def test_catalog_hit_uses_the_tenant_price(catalog):
    _, Session = catalog
    with Session() as db:
        db.query(PricingRule).delete()
        db.commit()
        _add_rule(db, price=8_000_000)

        price = lookup_catalog_price(
            db, client_id=1, location="Wakad", property_type="2BHK"
        )
        assert price == 80.0

        result = evaluate_budget_alignment(
            "80L", "Wakad", "2BHK", db=db, client_id=1
        )
        assert result["alignment_status"] == "excellent"


def test_catalog_miss_means_unknown_even_in_pune(catalog):
    _, Session = catalog
    with Session() as db:
        db.query(PricingRule).delete()
        db.query(InventoryUnit).delete()
        db.commit()

        assert lookup_catalog_price(
            db, client_id=1, location="Pune, Baner", property_type="3BHK"
        ) is None
        result = evaluate_budget_alignment(
            "1.2Cr", "Pune, Baner", "3BHK", db=db, client_id=1
        )
        assert result["alignment_status"] == "unknown"


def test_non_pune_location_is_supported(catalog):
    _, Session = catalog
    with Session() as db:
        db.query(PricingRule).delete()
        db.commit()
        _add_rule(db, location="Bengaluru, Whitefield", bhk="3BHK", price=11_000_000)

        result = evaluate_budget_alignment(
            "1.1Cr", "Bengaluru, Whitefield", "3BHK", db=db, client_id=1
        )
        assert result["alignment_status"] == "excellent"


def test_inventory_fallback_and_tenant_scope(catalog):
    _, Session = catalog
    with Session() as db:
        db.query(PricingRule).delete()
        db.query(InventoryUnit).delete()
        db.commit()
        db.add(
            InventoryUnit(
                client_id=1,
                tenant_id="Client_1",
                project_name="Serenity",
                unit_code="A-101",
                bhk="2BHK",
                location="Pune, Hinjewadi",
                list_price=9_000_000,
                status="available",
            )
        )
        db.commit()

        assert lookup_catalog_price(
            db, client_id=1, location="Hinjewadi", property_type="2BHK"
        ) == 90.0
        # A different tenant cannot read this row.
        assert lookup_catalog_price(
            db,
            client_id=1,
            location="Hinjewadi",
            property_type="2BHK",
            tenant_id="Client_2",
        ) is None


def test_behavior_location_uses_the_caller_catalog_only():
    from app.intelligence.behavior_signals import detect_behavior_signals

    bare = detect_behavior_signals("looking in wakad", {})
    assert bare["location_fixed"] is False
    hit = detect_behavior_signals("looking in wakad", {}, known_locations=["Wakad"])
    assert hit["location_fixed"] is True
    assert hit["detected_location"] == "Wakad"


def test_module_has_no_bundled_market_data():
    import app.intelligence.behavior_signals as behavior_signals
    from pathlib import Path

    source = inspect.getsource(budget_alignment)
    assert "PUNE_LOCATIONS" not in source
    assert not hasattr(budget_alignment, "get_average_price")
    behavior = inspect.getsource(behavior_signals)
    assert "PUNE_LOCATIONS" not in behavior
    data_manager = Path("app/data_manager.py").read_text(encoding="utf-8")
    assert "PUNE_LOCATIONS" not in data_manager
    assert "3cr" not in data_manager
