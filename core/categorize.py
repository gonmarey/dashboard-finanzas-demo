"""Rule-based categorisation. Pure functions.

Order:
1. Transfers to or from the holder's own name → internal.
2. Bizum sent: by its concept (text after ':'): how the user categorised that concept before,
   then the Bizum keyword rules, else the default (a Bizum without a useful concept →
   Restaurante). Bizum received: its own category (Bizum) unless the user made a rule for
   received Bizums with that concept.
3. Anything else: user rules (UI corrections) → the category the user has been giving that
   same merchant → YAML rules, each by ascending priority.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

OWN_TRANSFER = "Entre cuentas propias"


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.lower())
    no_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(no_accents.split())


@dataclass(frozen=True)
class Rule:
    pattern: str
    category: str
    direction: str = "any"  # in | out | any
    priority: int = 100
    origin: str = "yaml"  # yaml | user

    def matches(self, norm_desc: str, amount: Decimal, key: str = "") -> bool:
        """``key``: the merchant key of the description (user rules are stored as one)."""
        if self.direction == "in" and amount <= 0 or self.direction == "out" and amount >= 0:
            return False
        if self.pattern.startswith("re:"):
            return re.search(self.pattern[3:], norm_desc, flags=re.IGNORECASE) is not None
        pattern = normalize(self.pattern)
        if self.origin == "user":  # whole words only: 'once' must not match 'concepto'
            word = re.compile(rf"(?<!\w){re.escape(pattern)}(?!\w)")
            return bool(word.search(norm_desc) or key and word.search(key))
        return pattern in norm_desc


BIZUM_RULE_PREFIX = "bizum:"  # user rule keyed on a Bizum concept, e.g. "bizum:cena"


def is_bizum(description: str) -> bool:
    return normalize(description).startswith("bizum")


def bizum_concept(description: str) -> str:
    """'Bizum A Favor De X: Cena viernes' → 'cena viernes'; '' when there is none."""
    norm = normalize(description)
    if ":" not in norm:
        return ""
    concept = norm.split(":", 1)[1].replace("concepto", " ")
    concept = " ".join(concept.split())
    return "" if concept in ("", "sin concepto", "sin") else concept


class Categorizer:
    def __init__(
        self,
        rules: Iterable[Rule],
        own_names: Iterable[str] = (),
        history: dict[str, str] | None = None,
        bizum_rules: Iterable[Rule] = (),
        bizum_default: str | None = None,
        bizum_received: str | None = None,
        bizum_history: dict[str, str] | None = None,
    ):
        rules = sorted(rules, key=lambda r: r.priority)
        self.bizum_user = {  # (concept, direction) → category
            (r.pattern[len(BIZUM_RULE_PREFIX) :], r.direction): r.category
            for r in rules
            if r.origin == "user" and r.pattern.startswith(BIZUM_RULE_PREFIX)
        }
        self.user_rules = [
            r for r in rules if r.origin == "user" and not r.pattern.startswith(BIZUM_RULE_PREFIX)
        ]
        self.yaml_rules = [r for r in rules if r.origin != "user"]
        self.rules = self.user_rules + self.yaml_rules
        self.history = history or {}  # merchant_key → category the user gave it
        self.bizum_rules = sorted(bizum_rules, key=lambda r: r.priority)
        self.bizum_default = bizum_default
        self.bizum_received = bizum_received
        self.bizum_history = bizum_history or {}  # concept → category the user gave it
        names = [re.escape(normalize(n)) for n in own_names if n.strip()]
        self._own = (
            re.compile(rf"^transferencia( inmediata)? (a favor de|de) ({'|'.join(names)})\b")
            if names
            else None
        )

    def categorize(self, description: str, amount: Decimal) -> tuple[str | None, str | None]:
        """Return (category, source) where source is 'rule' or 'user'; (None, None) if unknown."""
        norm = normalize(description)
        if self._own and self._own.search(norm):
            return OWN_TRANSFER, "rule"
        if norm.startswith("bizum"):
            return self._bizum(description, amount)
        key = merchant_key(description)
        for r in self.user_rules:
            if r.matches(norm, amount, key):
                return r.category, "user"
        if (known := self.history.get(key)) is not None:
            return known, "rule"
        for r in self.yaml_rules:
            if r.matches(norm, amount):
                return r.category, "rule"
        return None, None

    def _bizum(self, description: str, amount: Decimal) -> tuple[str | None, str | None]:
        concept = bizum_concept(description)
        if amount > 0 and self.bizum_received:
            if (concept, "in") in self.bizum_user:
                return self.bizum_user[(concept, "in")], "user"
            return self.bizum_received, "rule"
        if concept:
            direction = "in" if amount > 0 else "out"
            for key in ((concept, direction), (concept, "any")):
                if key in self.bizum_user:
                    return self.bizum_user[key], "user"
            if concept in self.bizum_history:
                return self.bizum_history[concept], "rule"
            for r in self.bizum_rules:
                if r.matches(concept, amount):
                    return r.category, "rule"
        return (self.bizum_default, "rule") if self.bizum_default else (None, None)


_NOISE = re.compile(r"\b(pending|pendiente)\b|\d{3,}\S*|[*#]")


def merchant_key(description: str) -> str:
    """Stable, human-readable key used to turn a correction into a rule for similar movements."""
    norm = normalize(description)
    norm = re.split(r",| concepto:? | ref\.| referencia:| fecha ", norm)[0]
    norm = _NOISE.sub(" ", norm)
    return " ".join(norm.split())[:60]


def dedupe_key(description: str) -> str:
    """Description as used for duplicate detection (tolerates 'Pending' → settled renames)."""
    return " ".join(re.sub(r"\b(pending|pendiente)\b", " ", normalize(description)).split())
