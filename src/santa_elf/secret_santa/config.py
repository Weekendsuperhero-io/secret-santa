"""Load and check the Secret Santa config (a small JSON file)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

DEFAULT_VAULT = "Secret Santa"


class ConfigError(ValueError):
    """The config can't be used as written."""


@dataclass
class Person:
    name: str
    email: str = ""
    wishlist: List[str] = field(default_factory=list)
    budget: Optional[float] = None
    kid: bool = False


@dataclass
class Config:
    year: int
    budget: float
    vault: str
    people: List[Person]
    exclusions: Set[FrozenSet[str]]
    last_year: Dict[str, str]
    last_year_from_vault: bool = False
    kid_budget: Optional[float] = None
    adult_budget: Optional[float] = None

    @property
    def names(self) -> List[str]:
        return [p.name for p in self.people]

    def person(self, name: str) -> Person:
        for p in self.people:
            if p.name.lower() == name.strip().lower():
                return p
        raise ConfigError(f"No one called {name!r} is in the draw.")

    def budget_for(self, name: str) -> float:
        """The gift budget for someone, by order: their own, the kid or adult limit, the default."""
        p = self.person(name)
        if p.budget is not None:
            return float(p.budget)
        group = self.kid_budget if p.kid else self.adult_budget
        return float(group) if group is not None else float(self.budget)


def parse_config(data: Dict[str, Any]) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("The config must be a JSON object.")

    raw_people = data.get("participants") or []
    people: List[Person] = []
    for i, raw in enumerate(raw_people):
        if isinstance(raw, str):
            raw = {"name": raw}
        if not isinstance(raw, dict) or not str(raw.get("name", "")).strip():
            raise ConfigError(f"Participant {i + 1} needs a name.")
        wishes = raw.get("wishlist") or []
        if isinstance(wishes, str):
            wishes = [wishes]
        budget = raw.get("budget")
        people.append(
            Person(
                name=str(raw["name"]).strip(),
                email=str(raw.get("email", "")).strip(),
                wishlist=[str(w).strip() for w in wishes if str(w).strip()],
                budget=float(budget) if budget is not None else None,
                kid=bool(raw.get("kid", False)),
            )
        )

    if len(people) < 3:
        raise ConfigError("Secret Santa needs at least 3 people.")
    lowered = [p.name.lower() for p in people]
    dupes = sorted({n for n in lowered if lowered.count(n) > 1})
    if dupes:
        raise ConfigError("Each name must be unique: " + ", ".join(dupes))
    canonical = {p.name.lower(): p.name for p in people}

    def known(name: Any, where: str) -> str:
        key = str(name).strip().lower()
        if key not in canonical:
            raise ConfigError(f"{where} names {name!r}, who isn't a participant.")
        return canonical[key]

    exclusions: Set[FrozenSet[str]] = set()
    for group in data.get("exclusions") or []:
        if not isinstance(group, list) or len(group) < 2:
            raise ConfigError("Each exclusion is a list of 2 or more names, like [\"Ana\", \"Ben\"].")
        members = [known(n, "An exclusion") for n in group]
        # A group like a household: nobody in it draws anybody else in it.
        for a in members:
            for b in members:
                if a != b:
                    exclusions.add(frozenset((a, b)))

    # Names people typed as "don't match me with" on the sign-up site. Unknown
    # names are skipped (that person may not have signed up).
    for raw in raw_people:
        if not isinstance(raw, dict):
            continue
        me = canonical.get(str(raw.get("name", "")).strip().lower())
        for other in raw.get("avoid") or []:
            them = canonical.get(str(other).strip().lower())
            if me and them and me != them:
                exclusions.add(frozenset((me, them)))

    last_year_raw = data.get("last_year") or {}
    last_year_from_vault = False
    last_year: Dict[str, str] = {}
    if last_year_raw == "1password":
        last_year_from_vault = True
    elif isinstance(last_year_raw, dict):
        for giver, recipient in last_year_raw.items():
            last_year[known(giver, "last_year")] = known(recipient, "last_year")
    else:
        raise ConfigError('last_year is either {"Giver": "Recipient", ...} or "1password".')

    def money(key: str) -> Optional[float]:
        value = data.get(key)
        return float(value) if value is not None else None

    try:
        year = int(data.get("year"))
        budget = float(data.get("budget", 50))
        kid_budget, adult_budget = money("kid_budget"), money("adult_budget")
    except (TypeError, ValueError):
        raise ConfigError("year must be a number like 2026, and budgets numbers of dollars.") from None

    return Config(
        year=year,
        budget=budget,
        vault=str(data.get("vault") or DEFAULT_VAULT),
        people=people,
        exclusions=exclusions,
        last_year=last_year,
        last_year_from_vault=last_year_from_vault,
        kid_budget=kid_budget,
        adult_budget=adult_budget,
    )


def load_config(path: str) -> Config:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"Can't find the config file {path}.") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} isn't valid JSON (line {exc.lineno}).") from None
    return parse_config(data)


def blocked_pairs(cfg: Config) -> Set[Tuple[str, str]]:
    """Every (giver, recipient) pair the rules forbid, apart from giving to yourself."""
    blocked: Set[Tuple[str, str]] = set()
    for pair in cfg.exclusions:
        a, b = tuple(pair)
        blocked.add((a, b))
        blocked.add((b, a))
    for giver, recipient in cfg.last_year.items():
        blocked.add((giver, recipient))
    return blocked
