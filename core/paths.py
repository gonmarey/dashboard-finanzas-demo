"""Where the data and the configuration live: one setting each, the demo by default.

    FINANZAS_DATA_DIR    folder with the database and the exports (default: demo_data/)
    FINANZAS_CONFIG_DIR  folder with the YAML configuration    (default: config/)

Both can be set in the environment or in a git-ignored ``.env`` (see ``.env.example``). Real
data must live OUTSIDE the repository: any data or config folder inside it other than the
demo ones is refused, so personal files can't end up committed by accident.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
DEMO_DATA_DIR = ROOT / "demo_data"
DEMO_CONFIG_DIR = ROOT / "config"

load_dotenv(ROOT / ".env")


class UnsafeDataPathError(ValueError):
    pass


def _setting(name: str, default: Path) -> Path:
    raw = os.environ.get(name, "").strip()
    path = Path(raw).expanduser().resolve() if raw else default
    if path != default and path.is_relative_to(ROOT):
        raise UnsafeDataPathError(
            f"{name}={path} is inside the repository: keep real data and config outside it"
        )
    return path


def data_dir() -> Path:
    return _setting("FINANZAS_DATA_DIR", DEMO_DATA_DIR)


def config_dir() -> Path:
    return _setting("FINANZAS_CONFIG_DIR", DEMO_CONFIG_DIR)


def is_demo() -> bool:
    return data_dir() == DEMO_DATA_DIR
