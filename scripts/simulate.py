"""Offline sanity simulation for Defined Risk Theta sizing (not a backtest).

There is no kit grade-local for this race and no free historical option
chain to backtest against, so this script only checks the arithmetic the
strategy is built on: with the premium budget capped at 1.5% of equity,
what does the gamma=10 variance penalty look like across plausible weekly
outcomes? It simulates five daily splits where each day's return is the
premium book (<=1.5% of equity) moving by a drawn option-book return, and
reports the MPPM(gamma=10) distribution. Caveat: illustrative only — real
option returns are skewed, path-dependent, and fee/spread drag is modelled
as a flat haircut, not measured.
"""

from __future__ import annotations

import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
import strategy as st  # noqa: E402


def mppm_gamma10(daily_returns: list[float], periods: int = 252) -> float:
    gamma = 10.0
    total = sum((1.0 + r) ** (1.0 - gamma) for r in daily_returns)
    return (periods / (1.0 - gamma)) * math.log(total / len(daily_returns))


def run(trials: int = 20000, seed: int = 7) -> None:
    rng = random.Random(seed)
    # Daily option-book return: long premium, theta drag, occasional jumps.
    # Mean slightly negative (theta + spread/fees), fat right tail.
    for label, mu, sigma in (("flat underlying", -0.04, 0.18),
                             ("trending underlying", 0.05, 0.22),
                             ("violent week", -0.02, 0.45)):
        scores = []
        for _ in range(trials):
            rets = []
            for _day in range(5):
                book = rng.gauss(mu, sigma)
                book = max(book, -1.0)  # long premium cannot lose >100%
                rets.append(st.TOTAL_PREMIUM_FRAC * book)
            scores.append(mppm_gamma10(rets))
        scores.sort()
        print(f"{label:22s} MPPM p10={scores[trials//10]:+.3f} "
              f"median={scores[trials//2]:+.3f} p90={scores[9*trials//10]:+.3f} "
              f"P(>0)={sum(s > 0 for s in scores)/trials:.1%}")
    print("cash par = 0.000; a full premium wipeout in one day = "
          f"{mppm_gamma10([-st.TOTAL_PREMIUM_FRAC, 0, 0, 0, 0]):+.3f}")


if __name__ == "__main__":
    run()
