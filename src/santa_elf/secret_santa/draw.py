"""The draw: a fair, rule-respecting Secret Santa assignment.

"Fair" here means every valid assignment is equally likely. We get that with
rejection sampling: shuffle uniformly with the OS random source, keep the
result only if nobody draws themselves or a blocked match. Every valid
assignment has the same chance of being the first shuffle we keep.

Nothing in this module prints or logs a pairing.
"""

from __future__ import annotations

import random
from typing import Dict, List, Optional, Sequence, Set, Tuple

MAX_SHUFFLES = 200_000


class NoValidDraw(ValueError):
    """The rules leave no way to match everyone."""


def is_valid(assignment: Dict[str, str], names: Sequence[str], blocked: Set[Tuple[str, str]]) -> bool:
    if sorted(assignment) != sorted(names) or sorted(assignment.values()) != sorted(names):
        return False
    return all(g != r and (g, r) not in blocked for g, r in assignment.items())


def _allowed(names: Sequence[str], blocked: Set[Tuple[str, str]]) -> Dict[str, List[str]]:
    return {g: [r for r in names if r != g and (g, r) not in blocked] for g in names}


def _backtrack(names: Sequence[str], allowed: Dict[str, List[str]], rng: Optional[random.Random]) -> Optional[Dict[str, str]]:
    # Most constrained giver first keeps this fast for family-sized groups.
    order = sorted(names, key=lambda g: len(allowed[g]))
    taken: Set[str] = set()
    out: Dict[str, str] = {}

    def step(i: int) -> bool:
        if i == len(order):
            return True
        giver = order[i]
        options = list(allowed[giver])
        if rng is not None:
            rng.shuffle(options)
        for r in options:
            if r in taken:
                continue
            taken.add(r)
            out[giver] = r
            if step(i + 1):
                return True
            taken.discard(r)
            del out[giver]
        return False

    return dict(out) if step(0) else None


def check_feasible(names: Sequence[str], blocked: Set[Tuple[str, str]]) -> None:
    """Raise NoValidDraw with a helpful hint if the rules can't be met."""
    allowed = _allowed(names, blocked)
    stuck = [g for g, opts in allowed.items() if not opts]
    if stuck:
        raise NoValidDraw("The rules leave " + ", ".join(stuck) + " with nobody to give to. Loosen an exclusion.")
    if _backtrack(names, allowed, None) is None:
        raise NoValidDraw("The rules can't all be met at once. Try removing an exclusion or last year's rule.")


def draw(
    names: Sequence[str],
    blocked: Set[Tuple[str, str]],
    rng: Optional[random.Random] = None,
    max_shuffles: int = MAX_SHUFFLES,
) -> Dict[str, str]:
    """Return {giver: recipient}. Keep the result in memory; never print it."""
    names = list(names)
    if len(names) < 3:
        raise NoValidDraw("Secret Santa needs at least 3 people.")
    if len(set(names)) != len(names):
        raise NoValidDraw("Names must be unique.")
    rng = rng or random.SystemRandom()
    check_feasible(names, blocked)

    for _ in range(max_shuffles):
        recipients = names[:]
        rng.shuffle(recipients)
        candidate = dict(zip(names, recipients))
        if is_valid(candidate, names, blocked):
            return candidate

    # Very tight rules: fall back to a randomized search. Still random and
    # valid, but not perfectly uniform; this only happens when almost no
    # assignment fits.
    found = _backtrack(names, _allowed(names, blocked), rng)
    if found is None:  # pragma: no cover - check_feasible already proved one exists
        raise NoValidDraw("The rules can't all be met at once.")
    return found
