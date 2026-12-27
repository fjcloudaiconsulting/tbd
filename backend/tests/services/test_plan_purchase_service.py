"""``fund_in_order``: money shared over an ordered list of purchases."""
from decimal import Decimal

import pytest

from app.services.plan_purchase_service import fund_in_order


def _d(*amounts) -> list[Decimal]:
    return [Decimal(str(a)) for a in amounts]


PRICES = _d(600, 100, 300, 500)


def test_steady_money_completes_the_items_in_list_order():
    """The leftover of one item goes to the next in the SAME period: without
    that, the 100 item would hold up everything behind it. Neither price order
    nor an even split gives these periods."""
    result = fund_in_order(PRICES, _d(300, 300, 300, 300, 300))

    assert [i.complete_in for i in result.items] == [1, 2, 3, 4]
    assert [i.shares for i in result.items] == [
        _d(300, 300, 0, 0, 0),
        _d(0, 0, 100, 0, 0),
        _d(0, 0, 200, 100, 0),
        _d(0, 0, 0, 200, 300),
    ]
    assert [i.missing for i in result.items] == _d(0, 0, 0, 0)
    assert result.leftover == _d(0, 0, 0, 0, 0)


def test_a_short_and_an_empty_period_move_every_later_date():
    available = _d(300, 50, 0, 300, 300, 300, 300)
    result = fund_in_order(PRICES, available)

    assert [i.complete_in for i in result.items] == [3, 4, 5, 6]
    assert [i.shares for i in result.items] == [
        _d(300, 50, 0, 250, 0, 0, 0),
        _d(0, 0, 0, 50, 50, 0, 0),
        _d(0, 0, 0, 0, 250, 50, 0),
        _d(0, 0, 0, 0, 0, 250, 250),
    ]
    assert [sum(i.shares) for i in result.items] == PRICES
    assert result.leftover == _d(0, 0, 0, 0, 0, 0, 50)


def test_one_period_can_complete_several_items_to_the_cent():
    result = fund_in_order(_d("0.10", "0.20", "33.33"), _d("0.31", "33.33"))

    assert [i.complete_in for i in result.items] == [0, 0, 1]
    assert [i.shares for i in result.items] == [
        _d("0.10", 0), _d("0.20", 0), _d("0.01", "33.32"),
    ]
    assert result.leftover == _d(0, "0.01")


def test_an_item_never_completed_gives_the_amount_still_missing():
    result = fund_in_order(_d(100, "250.50", 40), _d(100, 100))

    assert [i.complete_in for i in result.items] == [0, None, None]
    assert [i.missing for i in result.items] == _d(0, "150.50", 40)


def test_an_item_that_needs_nothing_does_not_wait_for_the_ones_before_it():
    result = fund_in_order(_d(500, 0), _d(100, 0))

    assert [i.complete_in for i in result.items] == [None, 0]
    assert result.items[1].shares == _d(0, 0)


def test_no_periods_and_no_items():
    [item] = fund_in_order(_d(10), []).items
    assert (item.shares, item.complete_in, item.missing) == ([], None, Decimal("10"))

    empty = fund_in_order([], _d(300))
    assert (empty.items, empty.leftover) == ([], _d(300))


@pytest.mark.parametrize("needed, available", [
    (_d(100, -1), _d(50)),
    (_d(100), _d(50, -20)),
])
def test_negative_amounts_are_refused(needed, available):
    """A negative period would take money back out of an item."""
    with pytest.raises(ValueError):
        fund_in_order(needed, available)
