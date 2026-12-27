"""When a plan's purchases can be paid, in the household's own order."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class ItemFunding:
    shares: list[Decimal]  # what the item gets in each period
    complete_in: int | None  # index of the period it is complete in; None: in none
    missing: Decimal  # still needed after the last period


@dataclass(frozen=True)
class Funding:
    items: list[ItemFunding]  # in the order given
    leftover: list[Decimal]  # what no item needed, per period


def fund_in_order(needed: Sequence[Decimal], available: Sequence[Decimal]) -> Funding:
    """Share each period's ``available`` money over the items, first to last.

    ``needed`` is what each item still needs, in the household's order. An item
    takes all it can before the next one gets anything, and what it does not
    need goes to the next one in the same period. The leftover of a period is
    not carried into the next: ``available`` is what the caller says it is.

    An item that needs nothing is complete in the first period. Negative
    amounts raise: what a shortfall means is the caller's to decide.
    """
    if any(amount < 0 for amount in (*needed, *available)):
        raise ValueError("fund_in_order takes no negative amounts")

    missing = list(needed)
    shares: list[list[Decimal]] = [[] for _ in missing]
    complete_in: list[int | None] = [None] * len(missing)
    leftover: list[Decimal] = []
    for period, left in enumerate(available):
        for i, want in enumerate(missing):
            share = min(want, left)
            left -= share
            missing[i] = want - share
            shares[i].append(share)
            if complete_in[i] is None and missing[i] == 0:
                complete_in[i] = period
        leftover.append(left)
    return Funding(
        items=[ItemFunding(*item) for item in zip(shares, complete_in, missing)],
        leftover=leftover,
    )
