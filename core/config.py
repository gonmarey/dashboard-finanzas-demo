"""Load and validate the YAML configuration. Fails fast on invalid files.

The folder comes from core.paths (FINANZAS_CONFIG_DIR, default: the repository's demo config/).
Real configuration (accounts, holdings) lives outside the repository.
"""

import unicodedata
from datetime import date
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.db.models import AccountType, Bucket
from core.paths import config_dir

CONFIG_DIR = config_dir()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- targets.yaml ---------------------------------------------------------------


class BucketTarget(_Strict):
    weight: Decimal = Field(ge=0, le=1)
    band: Decimal = Field(ge=0, le=1)  # absolute tolerance, 0.03 = ±3 pp


class TargetsConfig(_Strict):
    buckets: dict[Bucket, BucketTarget]
    cash_buffer_eur: Decimal = Field(ge=0)

    @model_validator(mode="after")
    def _weights_sum_to_one(self):
        total = sum(t.weight for t in self.buckets.values())
        if total != Decimal(1):
            raise ValueError(f"target weights must sum to 1, got {total}")
        return self


# --- tax.yaml -------------------------------------------------------------------


class TaxBracket(_Strict):
    up_to: Decimal | None  # None = no upper limit
    rate: Decimal = Field(ge=0, le=1)


class TaxConfig(_Strict):
    fiscal_year: int
    verified_on: date | None
    source: str
    savings_base_brackets: list[TaxBracket]
    wash_sale_months: int = 2
    wash_sale_months_unlisted: int = 12
    cross_compensation_limit: Decimal = Decimal("0.25")
    interest_withholding: Decimal = Decimal("0.19")

    @field_validator("savings_base_brackets")
    @classmethod
    def _ascending_and_open_ended(cls, brackets: list[TaxBracket]):
        limits = [b.up_to for b in brackets[:-1]]
        if any(lim is None for lim in limits) or brackets[-1].up_to is not None:
            raise ValueError("only the last bracket may (and must) have up_to: null")
        if limits != sorted(limits):
            raise ValueError("brackets must be in ascending order")
        return brackets


# --- categories.yaml ------------------------------------------------------------

CategoryKind = Literal["expense", "income", "internal", "investment"]


class Category(_Strict):
    name: str
    kind: CategoryKind
    group: str | None = None  # expense subcategory block (see CategoriesConfig.groups)
    icon: str = "label"  # Material Symbols name
    slot: int | None = None  # fixed palette colour (expenses take their group's)
    fixed: bool = False  # a fixed cost by nature (rent-like bills, insurance)
    variable: bool = False  # never a fixed cost, even when charged every month (hairdresser)


class CategoryGroup(_Strict):
    name: str
    icon: str = "label"
    slot: int | None = None


class CategoryRule(_Strict):
    pattern: str  # case/accent-insensitive substring, or regex with prefix "re:"
    category: str
    direction: Literal["in", "out", "any"] = "any"
    priority: int = 100


class CategoriesConfig(_Strict):
    groups: list[CategoryGroup] = []
    categories: list[Category]
    bonus_patterns: list[str] = []  # payroll payments that are really the yearly bonus
    bizum_default: str | None = None  # a Bizum you send whose concept says nothing
    bizum_received: str | None = None  # every Bizum you receive, until you recategorise it
    bizum_concepts: list[CategoryRule] = []  # matched against the Bizum concept only
    rules: list[CategoryRule] = []

    @model_validator(mode="after")
    def _rules_reference_known_categories(self):
        known = {c.name for c in self.categories}
        used = {r.category for r in self.rules + self.bizum_concepts}
        used |= {c for c in (self.bizum_default, self.bizum_received) if c}
        unknown = used - known
        if unknown:
            raise ValueError(f"rules reference unknown categories: {sorted(unknown)}")
        groups = {g.name for g in self.groups}
        if self.groups and (missing := {c.group for c in self.categories if c.group} - groups):
            raise ValueError(f"categories reference unknown groups: {sorted(missing)}")
        return self

    def blocks(self) -> list[tuple[str, list[tuple[str | None, list[Category]]]]]:
        """Picker order: Ingresos, Gastos (one section per subcategory), No computable.

        Returns [(block, [(subcategory or None, categories A→Z)])]."""

        def az(cats):
            return sorted(cats, key=lambda c: _fold(c.name))

        expense = [c for c in self.categories if c.kind == "expense"]
        order = [g.name for g in self.groups]
        order += sorted({c.group for c in expense if c.group} - set(order))
        gastos = [(g, az(c for c in expense if c.group == g)) for g in order]
        if loose := [c for c in expense if not c.group]:
            gastos.append((None, az(loose)))
        out = [
            ("Ingresos", [(None, az(c for c in self.categories if c.kind == "income"))]),
            ("Gastos", [(g, cats) for g, cats in gastos if cats]),
            (
                "No computable",
                [(None, az(c for c in self.categories if c.kind in ("internal", "investment")))],
            ),
        ]
        return [(b, [(g, cats) for g, cats in sections if cats]) for b, sections in out]


def _fold(text: str) -> str:
    """Case- and accent-insensitive sort key (Óptica sorts with O)."""
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()


# --- instruments.yaml -----------------------------------------------------------


class InstrumentCfg(_Strict):
    id: str  # ISIN or ticker
    name: str
    type: Literal["fund", "etf", "stock", "bond", "cash"]
    asset_class: Literal["equity", "bond", "real_estate", "cash"]
    bucket: Bucket
    ter: Decimal | None = None
    accumulating: bool = True
    transferable: bool = False
    platform: str | None = None
    in_portfolio: bool = True
    price_source_ids: dict[str, str] = {}
    aliases: list[str] = []  # how the platform names it (e.g. in the broker's order emails)
    note: str | None = None


class OverlapRule(_Strict):
    instrument: str
    overlaps_with: list[str]
    reason: str


class InstrumentsConfig(_Strict):
    instruments: list[InstrumentCfg]
    benchmark: str | None = None
    overlaps: list[OverlapRule] = []

    @model_validator(mode="after")
    def _unique_and_known_ids(self):
        ids = [i.id for i in self.instruments]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate instrument ids")
        referenced = {o.instrument for o in self.overlaps} | {
            x for o in self.overlaps for x in o.overlaps_with
        }
        if self.benchmark:
            referenced.add(self.benchmark)
        if unknown := referenced - set(ids):
            raise ValueError(f"unknown instruments referenced: {sorted(unknown)}")
        return self

    def by_id(self) -> dict[str, InstrumentCfg]:
        return {i.id: i for i in self.instruments}


# --- accounts.yaml --------------------------------------------------------


class AccountCfg(_Strict):
    name: str
    institution: str
    type: AccountType
    currency: str = "EUR"
    iban: str | None = None
    holds_cash: bool = True  # False for cards and investment-only accounts


class WalletCfg(_Strict):
    """Card payments logged at payment time by a phone shortcut, before the statement."""

    account: str  # card account the payments belong to
    file: str | None = None  # text file the shortcut appends to


class AccountsConfig(_Strict):
    accounts: list[AccountCfg] = []
    wallet: WalletCfg | None = None
    # Bank card email alerts: last 4 digits of each card → its account. Alerts for cards not
    # listed are ignored (a debit card's payments already arrive through the bank sync).
    card_alerts: dict[str, str] = {}
    # Holder names as they appear in bank concepts: transfers to/from them are internal.
    own_names: list[str] = []
    # Own IBANs held outside tracked accounts (e.g. brokers) for transfer detection.
    other_own_ibans: list[str] = []


# --- holdings.yaml --------------------------------------------------------


class BalanceCfg(_Strict):
    account: str
    as_of: date
    amount: Decimal


class ManualLotCfg(_Strict):
    instrument: str
    platform: str
    acquired_on: date
    units: Decimal = Field(gt=0)
    cost_eur: Decimal | None = Field(default=None, ge=0)


class TransferCfg(_Strict):
    executed_on: date
    from_instrument: str
    to_instrument: str
    units_out: Decimal = Field(gt=0)
    units_in: Decimal = Field(gt=0)
    value_eur: Decimal = Field(gt=0)


class HoldingsConfig(_Strict):
    imports_dir: Path | None = None
    balances: list[BalanceCfg] = []
    lots: list[ManualLotCfg] = []
    transfers: list[TransferCfg] = []


# --- loaders --------------------------------------------------------------------


def _read(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_targets(config_dir: Path = CONFIG_DIR) -> TargetsConfig:
    """Re-read whenever the file changes: it can also be edited from the phone (sync job)."""
    path = config_dir / "targets.yaml"
    return _load_targets(path, path.stat().st_mtime_ns if path.exists() else 0)


@cache
def _load_targets(path: Path, _mtime: int) -> TargetsConfig:
    return TargetsConfig.model_validate(_read(path))


@cache
def load_tax(config_dir: Path = CONFIG_DIR) -> TaxConfig:
    return TaxConfig.model_validate(_read(config_dir / "tax.yaml"))


@cache
def load_categories(config_dir: Path = CONFIG_DIR) -> CategoriesConfig:
    return CategoriesConfig.model_validate(_read(config_dir / "categories.yaml"))


@cache
def load_instruments(config_dir: Path = CONFIG_DIR) -> InstrumentsConfig:
    return InstrumentsConfig.model_validate(_read(config_dir / "instruments.yaml"))


@cache
def load_accounts(config_dir: Path = CONFIG_DIR) -> AccountsConfig:
    path = config_dir / "accounts.yaml"
    return AccountsConfig.model_validate(_read(path)) if path.exists() else AccountsConfig()


def load_holdings(config_dir: Path = CONFIG_DIR) -> HoldingsConfig:
    path = config_dir / "holdings.yaml"
    return HoldingsConfig.model_validate(_read(path)) if path.exists() else HoldingsConfig()


def load_all(config_dir: Path = CONFIG_DIR) -> dict[str, BaseModel]:
    """Validate every config file; used at app start-up and in tests."""
    return {
        "targets": load_targets(config_dir),
        "tax": load_tax(config_dir),
        "categories": load_categories(config_dir),
        "instruments": load_instruments(config_dir),
        "accounts": load_accounts(config_dir),
    }


TARGETS_HEADER = """\
# Asignación objetivo por bucket sobre el patrimonio (posiciones + cash). Los pesos suman 1.
# band = tolerancia absoluta (0.03 = ±3 pp) antes de alertar de drift.
# Editable desde el dashboard (Ajustes → Objetivos); se valida antes de guardar.
"""


def save_targets(targets: TargetsConfig, config_dir: Path = CONFIG_DIR) -> None:
    """Validate and persist targets.yaml (atomic write), then invalidate the cached copy."""
    TargetsConfig.model_validate(targets.model_dump())
    lines = [TARGETS_HEADER, "buckets:"]
    for bucket, t in targets.buckets.items():
        lines.append(f"  {bucket.value + ':':<9} {{ weight: {t.weight}, band: {t.band} }}")
    lines += ["", f"cash_buffer_eur: {targets.cash_buffer_eur}", ""]
    path = config_dir / "targets.yaml"
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    tmp.replace(path)
    _load_targets.cache_clear()
