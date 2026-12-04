"""Custom column types.

SQLite has no real decimal type (NUMERIC is stored as float), so money and fund
units are persisted as TEXT and round-tripped through ``Decimal`` losslessly.
"""

from decimal import Decimal

from sqlalchemy import String
from sqlalchemy.types import TypeDecorator


class DecimalText(TypeDecorator[Decimal]):
    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, float):
            raise TypeError("Refusing float for DecimalText column; use Decimal or str")
        return str(Decimal(value))

    def process_result_value(self, value, dialect):
        return None if value is None else Decimal(value)
