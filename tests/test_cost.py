"""The cost estimate: simple arithmetic, so the tests pin its constants and its wording."""

from __future__ import annotations

import dataclasses

import pytest

from fx_tick_fetch import cost
from fx_tick_fetch.cost import (
    AWS_LIST_RATE,
    GET_PER_1000,
    LIST_PER_1000,
    WIKI_RATE,
    Estimate,
    estimate,
)

GB = 1024**3


def test_the_published_rates() -> None:
    assert WIKI_RATE == 0.02
    assert AWS_LIST_RATE == 0.09
    assert GET_PER_1000 == 0.0004
    assert LIST_PER_1000 == 0.005
    assert WIKI_RATE < AWS_LIST_RATE


def test_nothing_fetched_costs_nothing() -> None:
    assert estimate(0, 0, 0) == Estimate(low=0.0, high=0.0, requests=0.0)


def test_one_gib_is_priced_at_both_rates() -> None:
    got = estimate(GB, 0, 0)

    assert got.low == pytest.approx(0.02)
    assert got.high == pytest.approx(0.09)
    assert got.requests == 0.0


def test_a_gb_is_a_gibibyte_not_a_billion_bytes() -> None:
    assert estimate(10**9, 0, 0).low < estimate(GB, 0, 0).low
    assert estimate(10**9, 0, 0).low == pytest.approx(10**9 / GB * 0.02)


def test_the_data_cost_is_linear_in_bytes() -> None:
    assert estimate(5 * GB, 0, 0).low == pytest.approx(5 * estimate(GB, 0, 0).low)
    assert estimate(5 * GB, 0, 0).high == pytest.approx(5 * estimate(GB, 0, 0).high)


def test_requests_are_priced_per_thousand() -> None:
    assert estimate(0, 1000, 0).requests == pytest.approx(0.0004)
    assert estimate(0, 0, 1000).requests == pytest.approx(0.005)
    assert estimate(0, 2500, 400).requests == pytest.approx(2.5 * 0.0004 + 0.4 * 0.005)


def test_requests_do_not_depend_on_the_bytes() -> None:
    assert estimate(0, 100, 10).requests == estimate(GB, 100, 10).requests


def test_the_data_cost_does_not_depend_on_requests() -> None:
    a, b = estimate(GB, 0, 0), estimate(GB, 5000, 50)

    assert (a.low, a.high) == (b.low, b.high)


def test_estimate_uses_the_module_rates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cost, "WIKI_RATE", 1.0)
    monkeypatch.setattr(cost, "AWS_LIST_RATE", 2.0)
    monkeypatch.setattr(cost, "GET_PER_1000", 3.0)
    monkeypatch.setattr(cost, "LIST_PER_1000", 4.0)

    assert estimate(GB, 1000, 1000) == Estimate(low=1.0, high=2.0, requests=7.0)


def test_estimate_is_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        estimate(0, 0, 0).low = 1.0  # type: ignore[misc]


def test_describe_spells_out_the_range_and_the_requests() -> None:
    text = estimate(GB, 1000, 1000).describe(GB, 1000, 1000)

    assert text == (
        "estimated AWS cost: about $0.03 to $0.10 for 1.000 GB, 1,000 GET and 1,000 LIST "
        "requests (at $0.02 to $0.09 per GB transferred; an estimate, AWS bills you: see README)"
    )


def test_describe_for_nothing() -> None:
    assert estimate(0, 0, 0).describe(0, 0, 0) == (
        "estimated AWS cost: under $0.01 for 0.0 MB, 0 GET and 0 LIST requests "
        "(at $0.02 to $0.09 per GB transferred; an estimate, AWS bills you: see README)"
    )


def test_describe_groups_thousands_and_adds_the_requests_to_both_ends() -> None:
    nbytes, gets, lists = 100 * GB, 1_234_567, 89
    est = estimate(nbytes, gets, lists)
    text = est.describe(nbytes, gets, lists)

    assert "about $2.49 to $9.49 for 100.000 GB, 1,234,567 GET and 89 LIST requests" in text
    assert "1,234,567 GET and 89 LIST requests" in text
    assert est.requests == pytest.approx(1234.567 * 0.0004 + 0.089 * 0.005)
    assert est.requests == pytest.approx(0.4943, abs=1e-4)


def test_describe_reports_the_given_figures_not_the_estimates() -> None:
    est = estimate(GB, 0, 0)

    assert "for 2.000 GB, 0 GET" in est.describe(2 * GB, 0, 0)
    assert "5 GET and 7 LIST" in est.describe(GB, 5, 7)


def test_describe_uses_megabytes_for_a_small_run() -> None:
    text = estimate(1_500_000, 4, 1).describe(1_500_000, 4, 1)

    assert text.startswith("estimated AWS cost: under $0.01 for 1.4 MB, 4 GET and 1 LIST request ")


def test_describe_counts_one_listing_in_the_singular() -> None:
    assert "1 GET and 1 LIST request (at" in estimate(758, 1, 1).describe(758, 1, 1)
    assert "1 GET and 2 LIST requests (at" in estimate(758, 1, 2).describe(758, 1, 2)


def test_describe_shows_a_range_once_it_is_worth_a_cent() -> None:
    text = estimate(GB, 0, 0).describe(GB, 0, 0)

    assert text.startswith("estimated AWS cost: about $0.02 to $0.09 for 1.000 GB, ")


def test_describe_gives_one_figure_when_both_rates_round_to_the_same_cent() -> None:
    """Not 'about $0.01 to $0.01': a year of minute candles costs a cent at either rate."""
    nbytes, gets, lists = 73_190_604, 8_618, 284
    text = estimate(nbytes, gets, lists).describe(nbytes, gets, lists)

    assert text.startswith("estimated AWS cost: about $0.01 for 69.8 MB, 8,618 GET and 284 LIST ")


@pytest.mark.parametrize(
    ("nbytes", "text"),
    [
        (0, "0.0 MB"),
        (1, "1 byte"),
        (999, "999 bytes"),
        (1000, "1,000 bytes"),
        (1023, "1,023 bytes"),
        (1024, "1.0 KB"),
        (9629, "9.4 KB"),
        (52_428, "51.2 KB"),
        (52_429, "0.1 MB"),
        (1_572_864, "1.5 MB"),
        (1_073_741_824, "1,024.0 MB"),
    ],
)
def test_size_never_calls_a_file_zero_megabytes(nbytes: int, text: str) -> None:
    """A daily candle file is a few kilobytes: "0.0 MB" reads as an empty download."""
    assert cost.size(nbytes) == text


def test_describe_does_not_say_about_nothing_to_a_cent() -> None:
    """100 MB: the low rate rounds to $0.00, the high one to $0.01."""
    nbytes = 100 * 1024 * 1024

    text = cost.estimate(nbytes, 0, 0).describe(nbytes, 0, 0)

    assert text.startswith("estimated AWS cost: up to about $0.01 for 100.0 MB, ")
