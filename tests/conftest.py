from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from core.db.session import ROOT, make_engine


@pytest.fixture
def migrated_engine(tmp_path: Path):
    """A fresh SQLite DB upgraded to Alembic head."""
    engine = make_engine(tmp_path / "test.db")
    cfg = Config(str(ROOT / "alembic.ini"))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")
    return engine
