"""What a run is likely to cost on the caller's AWS bill. An estimate, never a promise.

AWS prices change and differ by region; the README's Cost section says where to look.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "AWS_LIST_RATE",
    "GET_PER_1000",
    "LIST_PER_1000",
    "WIKI_RATE",
    "Estimate",
    "estimate",
    "size",
]

#: dollars per GB transferred, as Dukascopy's wiki works with it
WIKI_RATE = 0.02
#: dollars per GB, AWS's list price for data out to the internet
AWS_LIST_RATE = 0.09
GET_PER_1000 = 0.0004
LIST_PER_1000 = 0.005
_GB = 1024**3


@dataclass(frozen=True)
class Estimate:
    low: float
    high: float
    requests: float

    def describe(self, nbytes: int, gets: int, lists: int) -> str:
        low, high = self.low + self.requests, self.high + self.requests
        if high < 0.005:
            cost = "under $0.01"
        elif f"{low:,.2f}" == f"{high:,.2f}":  # both rates round to the same cent
            cost = f"about ${high:,.2f}"
        elif low < 0.005:  # "about $0.00 to $0.01" would read as free
            cost = f"up to about ${high:,.2f}"
        else:
            cost = f"about ${low:,.2f} to ${high:,.2f}"
        amount = f"{nbytes / _GB:,.3f} GB" if nbytes >= _GB / 10 else size(nbytes)

        return (
            f"estimated AWS cost: {cost} for {amount}, {gets:,} GET and {lists:,} LIST "
            f"request{'s' * (lists != 1)} (at ${WIKI_RATE} to ${AWS_LIST_RATE} per GB "
            f"transferred; an estimate, AWS bills you: see README)"
        )


def size(nbytes: int) -> str:
    """Bytes for a person: megabytes (2^20), or kilobytes, or bytes, where megabytes would
    read 0.0."""
    if 0 < nbytes < 1024:
        return f"{nbytes:,} byte{'s' * (nbytes != 1)}"
    if 0 < nbytes < 0.05 * 1024**2:
        return f"{nbytes / 1024:,.1f} KB"

    return f"{nbytes / 1024**2:,.1f} MB"


def estimate(nbytes: int, gets: int, lists: int) -> Estimate:
    gb = nbytes / _GB

    return Estimate(
        low=gb * WIKI_RATE,
        high=gb * AWS_LIST_RATE,
        requests=gets / 1000 * GET_PER_1000 + lists / 1000 * LIST_PER_1000,
    )
