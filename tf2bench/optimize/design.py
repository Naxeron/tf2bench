"""Two-level orthogonal screening designs (Plackett-Burman, by Paley's construction).

A design with N runs estimates up to N - 1 on/off factors at once: every factor is on in
exactly half the runs, and any two factors are on together in exactly a quarter. Each effect
is then an average over N/2 runs against the other N/2, so all of them are estimated with the
precision that one-at-a-time testing would need N/2 repeats per factor to reach.
"""

from __future__ import annotations

SIZES = (8, 12, 20, 24, 32, 44, 48, 60)      # N with N - 1 prime and congruent to 3 mod 4


def paley(runs: int) -> list[list[bool]]:
    """An N-run design: N rows of N - 1 on/off settings."""
    if runs not in SIZES:
        raise ValueError(f"No design with {runs} runs; choose one of {SIZES}")
    p = runs - 1
    residues = {(k * k) % p for k in range(1, p)}
    rows = [[i == j or ((j - i) % p) in residues for j in range(p)] for i in range(p)]
    rows.append([False] * p)
    return rows


def runs_for(factors: int, spare: int = 3) -> int:
    """Smallest design that fits ``factors`` and leaves ``spare`` degrees of freedom for error."""
    for runs in SIZES:
        if runs - 1 - factors >= spare:
            return runs
    raise ValueError(f"{factors} factors are more than the largest design ({SIZES[-1]} runs) can hold")
