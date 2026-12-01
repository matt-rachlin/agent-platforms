"""``loom.stats`` — bootstrap CI + pass^k against known fixtures.

The reliability primitives the certification harness rests on. pass^k's
``None``-when-``k>n`` (insufficient-data) semantics is the load-bearing property:
a cell that merely lacks seeds must not read as ``0.0`` (reliably-fails).
"""

from __future__ import annotations

import math

from loom.stats import bootstrap_ci, pass_hat_k


def test_bootstrap_ci_all_pass_is_degenerate() -> None:
    mean, lo, hi = bootstrap_ci([1.0] * 8, seed=0)
    assert mean == 1.0
    assert lo == 1.0
    assert hi == 1.0


def test_bootstrap_ci_all_fail_is_zero() -> None:
    mean, lo, hi = bootstrap_ci([0.0] * 8, seed=0)
    assert mean == 0.0
    assert lo == 0.0
    assert hi == 0.0


def test_bootstrap_ci_empty() -> None:
    assert bootstrap_ci([], seed=0) == (0.0, 0.0, 0.0)


def test_bootstrap_ci_mixed_mean_and_bracketing() -> None:
    values = [1.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0]
    mean, lo, hi = bootstrap_ci(values, seed=0)
    assert mean == 0.5
    # the interval brackets the mean and stays in [0, 1]
    assert 0.0 <= lo <= 0.5 <= hi <= 1.0
    assert lo < hi  # non-degenerate sample → real interval


def test_bootstrap_ci_booleans_accepted() -> None:
    mean, _lo, _hi = bootstrap_ci([True, True, False, True], seed=0)
    assert mean == 0.75


def test_bootstrap_ci_reproducible_with_seed() -> None:
    values = [1.0, 0.0, 1.0, 0.0, 1.0]
    assert bootstrap_ci(values, seed=42) == bootstrap_ci(values, seed=42)


def test_pass_hat_k_all_pass() -> None:
    # C(8,4)/C(8,4) = 1.0
    assert pass_hat_k([True] * 8, 4) == 1.0


def test_pass_hat_k_partial() -> None:
    # 4 of 8 pass, k=4 → C(4,4)/C(8,4) = 1/70
    got = pass_hat_k([True, True, True, True, False, False, False, False], 4)
    assert got is not None
    assert math.isclose(got, math.comb(4, 4) / math.comb(8, 4))


def test_pass_hat_k_insufficient_passes_is_zero() -> None:
    # 2 pass of 8, k=4 → not enough passers → 0.0 (unreliable, NOT None)
    assert pass_hat_k([True, True, False, False, False, False, False, False], 4) == 0.0


def test_pass_hat_k_insufficient_seeds_is_none() -> None:
    # k > n → None (insufficient data), distinct from 0.0
    assert pass_hat_k([True, True, True], 4) is None


def test_pass_hat_k_k_equals_n() -> None:
    assert pass_hat_k([True, True, True, True], 4) == 1.0
    assert pass_hat_k([True, True, True, False], 4) == 0.0


def test_pass_hat_k_nonpositive_k_defensive() -> None:
    assert pass_hat_k([True, False], 0) == 0.0
    assert pass_hat_k([True, False], -1) == 0.0


def test_pass_hat_k_none_vs_zero_are_distinct() -> None:
    # the whole point of the fail-closed semantics: two very different cells
    reliably_fails = pass_hat_k([False] * 8, 4)  # enough seeds, none pass
    lacks_seeds = pass_hat_k([True, True], 4)  # too few seeds
    assert reliably_fails == 0.0
    assert lacks_seeds is None
    assert reliably_fails is not lacks_seeds
