"""The random source of a fuzzed run, which its ids and tokens come from
(the conventions' fuzzing.md, One Random Source)."""

import random

from hypothesis import strategies


def run_rngs() -> strategies.SearchStrategy[random.Random]:
    """One drawn seed. Not the default, which draws each value: Hypothesis
    prefers small values and repeats them, so ids collide (a duplicate among
    60 in 52% of 2,000 sources, 01-Dec-2026), and a run fails on a primary
    key instead of on a bug."""
    return strategies.randoms(use_true_random=True)
