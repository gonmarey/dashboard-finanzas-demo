from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from core.db.models import Base, Bucket, Instrument, Lot, LotOrigin


def test_migrations_match_models(migrated_engine):
    tables = set(inspect(migrated_engine).get_table_names()) - {"alembic_version"}
    assert tables == set(Base.metadata.tables)


def test_decimal_roundtrip_is_lossless(migrated_engine):
    with Session(migrated_engine) as s, s.begin():
        s.add(Instrument(id="X", name="x", type="fund", asset_class="equity", bucket=Bucket.EQUITY))
        s.add(
            Lot(
                instrument_id="X",
                platform="Bróker Ejemplo",
                acquired_on=date(2024, 1, 2),
                units=Decimal("123.456789"),
                cost_eur=Decimal("0.10") + Decimal("0.20"),
                origin=LotOrigin.BUY,
            )
        )
    with Session(migrated_engine) as s:
        lot = s.query(Lot).one()
        assert lot.units == Decimal("123.456789")
        assert lot.cost_eur == Decimal("0.30")


def test_float_is_rejected(migrated_engine):
    with Session(migrated_engine) as s:
        s.add(Instrument(id="Y", name="y", type="fund", asset_class="equity", bucket=Bucket.EQUITY))
        s.add(
            Lot(
                instrument_id="Y",
                platform="p",
                acquired_on=date(2024, 1, 2),
                units=1.1,
                cost_eur=Decimal(1),
                origin=LotOrigin.BUY,
            )
        )
        with pytest.raises(Exception, match="float"):
            s.flush()
