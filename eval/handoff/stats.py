"""Paired handoff outcomes with a repository as the unit of sign exchangeability."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from fractions import Fraction


def _sign_flip(effects: list[Fraction]) -> tuple[float | None, str]:
    """Exact two-sided tail for the absolute equally weighted repository mean."""
    if not effects:
        return None, "No complete task pairs."
    nonzero = [d for d in effects if d]
    if not nonzero:
        return 1.0, "Every repository has zero mean difference."
    # The denominator of the mean stays fixed. Keep exact sums and multiplicities
    # so ties are counted and identical effects still represent distinct repos.
    counts = Counter({Fraction(0): 1})
    for effect in nonzero:
        updated = Counter()
        for value, count in counts.items():
            updated[value + effect] += count
            updated[value - effect] += count
        counts = updated
    observed = abs(sum(nonzero))
    tail = sum(count for value, count in counts.items() if abs(value) >= observed)
    flips = 2 ** len(nonzero)
    return tail / flips, (
        f"{len(nonzero)} nonzero repository effects. "
        f"Smallest attainable two-sided p-value under independent sign flips is {2 / flips:g}."
    )


def paired(rows: Iterable[Mapping], control: str, treatment: str) -> dict[str, dict]:
    """Compare treatment minus control per reader. Ignore other conditions.

    Count each observed task with an absent side or null outcome once as missing.
    Percentage-point effects and the sign test use only complete pairs. Each
    repository contributes its mean task difference to the sign-flip test.
    """
    if control == treatment or not all(isinstance(s, str) and s.strip() for s in (control, treatment)):
        raise ValueError("Choose two distinct nonempty conditions")
    readers = defaultdict(dict)
    for row in rows:
        if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("reader", "repo", "task", "condition")):
            raise ValueError("Expected nonempty reader, repo, task and condition identifiers")
        condition = row["condition"]
        if condition not in (control, treatment):
            continue
        if "passed" not in row or (row["passed"] is not None and type(row["passed"]) is not bool):
            raise ValueError("Missing or invalid passed outcome")
        budget, digest = row.get("budget"), row.get("asset_sha256")
        if type(budget) is not int or budget <= 0:
            raise ValueError("Expected a positive integer budget")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            raise ValueError("Expected a SHA-256 asset digest")
        key = (row["repo"], row["task"])
        group = readers[row["reader"]].setdefault(key, {})
        if condition in group:
            raise ValueError(f"Duplicate {condition!r} result for {key!r}")
        group[condition] = (budget, digest.lower(), row["passed"])

    results = {}
    for reader, tasks in sorted(readers.items()):
        by_repo = defaultdict(list)
        outcomes = Counter()
        for (repo, task), group in tasks.items():
            if len(group) != 2:
                continue
            a, b = group[control], group[treatment]
            if a[:2] != b[:2]:
                raise ValueError(f"Budget or frozen asset mismatch for {(reader, repo, task)!r}")
            if a[2] is None or b[2] is None:
                continue
            delta = int(b[2]) - int(a[2])
            outcomes[delta] += 1
            by_repo[repo].append(delta)
        n = outcomes.total()
        effects = [Fraction(sum(ds), len(ds)) for ds in by_repo.values()]
        p, note = _sign_flip(effects)
        results[reader] = {
            "pairs": n, "missing": len(tasks) - n,
            "improved": outcomes[1], "regressed": outcomes[-1], "ties": outcomes[0],
            "delta_pp": round(100 * (outcomes[1] - outcomes[-1]) / n, 2) if n else None,
            "repos": len(effects),
            "repo_delta_pp": round(float(100 * sum(effects) / len(effects)), 2) if effects else None,
            "p_two_sided": p, "note": note,
        }
    return results
