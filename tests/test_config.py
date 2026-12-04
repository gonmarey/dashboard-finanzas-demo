import shutil
from decimal import Decimal

import pytest
from pydantic import ValidationError

from core.config import CONFIG_DIR, load_all, load_targets, load_tax


def test_repo_config_is_valid():
    cfg = load_all()
    assert sum(t.weight for t in cfg["targets"].buckets.values()) == Decimal(1)


def test_targets_must_sum_to_one(tmp_path):
    (tmp_path / "targets.yaml").write_text(
        "buckets:\n  Equity: {weight: 0.5, band: 0.05}\ncash_buffer_eur: 0\n"
    )
    with pytest.raises(ValidationError, match="sum to 1"):
        load_targets(tmp_path)


def test_tax_brackets_must_be_open_ended(tmp_path):
    shutil.copy(CONFIG_DIR / "tax.yaml", tmp_path / "tax.yaml")
    text = (tmp_path / "tax.yaml").read_text().replace("up_to: null", "up_to: 999999")
    (tmp_path / "tax.yaml").write_text(text)
    with pytest.raises(ValidationError, match="last bracket"):
        load_tax(tmp_path)


def test_unknown_keys_are_rejected(tmp_path):
    (tmp_path / "targets.yaml").write_text(
        "buckets:\n  Equity: {weight: 1, band: 0.05, typo: 1}\ncash_buffer_eur: 0\n"
    )
    with pytest.raises(ValidationError):
        load_targets(tmp_path)


def test_save_targets_roundtrip(tmp_path):
    from core.config import BucketTarget, TargetsConfig, save_targets
    from core.db.models import Bucket

    cfg = TargetsConfig(
        buckets={
            Bucket.EQUITY: BucketTarget(weight=Decimal("0.9"), band=Decimal("0.05")),
            Bucket.REAL_ESTATE: BucketTarget(weight=Decimal("0.1"), band=Decimal("0.02")),
        },
        cash_buffer_eur=Decimal(0),
    )
    save_targets(cfg, tmp_path)
    assert load_targets(tmp_path) == cfg


def test_save_targets_rejects_invalid_sum(tmp_path):
    from core.config import BucketTarget, TargetsConfig
    from core.db.models import Bucket

    with pytest.raises(ValidationError):
        TargetsConfig(
            buckets={Bucket.EQUITY: BucketTarget(weight=Decimal("0.8"), band=Decimal(0))},
            cash_buffer_eur=Decimal(0),
        )
