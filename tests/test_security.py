"""Guards for the non-negotiable rules: localhost only, real data never inside the repository."""

import subprocess

import pytest

from core import paths
from core.db.session import ROOT


def test_the_dashboard_listens_on_localhost_only():
    from app import local_page

    assert local_page.HOST == "127.0.0.1"
    assert all(h.split(":")[0] in ("localhost", "127.0.0.1") for h in local_page.HOSTS)


def test_sensitive_paths_are_gitignored():
    sensitive = [
        ".env",
        "demo_data/finanzas.db",
        "data/finanzas.db",
        "core/finanzas.db",
        "config/accounts.local.yaml",
        "app/extracto.xls",
        "jobs/movimientos.csv",
        "key.pem",
        "dist/finanzas-dashboard-1.0.0.mcpb",
        "notas-personales.txt",  # anything new at the top level is ignored by default
    ]
    out = subprocess.run(
        ["git", "check-ignore", *sensitive], cwd=ROOT, capture_output=True, text=True
    )
    assert sorted(out.stdout.split()) == sorted(sensitive)


@pytest.mark.parametrize(
    "path", [".env.example", "config/accounts.yaml", "generate_demo_data.py", "docs/index.html"]
)
def test_code_and_demo_config_are_committable(path):
    rc = subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT).returncode
    assert rc == 1, f"{path} should be committable"


def test_data_and_config_default_to_the_demo(monkeypatch):
    monkeypatch.delenv("FINANZAS_DATA_DIR", raising=False)
    monkeypatch.delenv("FINANZAS_CONFIG_DIR", raising=False)
    assert paths.data_dir() == ROOT / "demo_data"
    assert paths.config_dir() == ROOT / "config"
    assert paths.is_demo()


def test_real_data_outside_the_repo_is_accepted(monkeypatch, tmp_path):
    monkeypatch.setenv("FINANZAS_DATA_DIR", str(tmp_path))
    assert paths.data_dir() == tmp_path.resolve()
    assert not paths.is_demo()


@pytest.mark.parametrize("inside", ["data", "demo_data/../data", "config/private", "."])
def test_data_or_config_inside_the_repo_is_refused(monkeypatch, inside):
    monkeypatch.setenv("FINANZAS_DATA_DIR", str(ROOT / inside))
    with pytest.raises(paths.UnsafeDataPathError):
        paths.data_dir()
    monkeypatch.setenv("FINANZAS_CONFIG_DIR", str(ROOT / inside))
    with pytest.raises(paths.UnsafeDataPathError):
        paths.config_dir()
