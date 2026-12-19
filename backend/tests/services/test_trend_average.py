"""``spending_service.trend_average`` / ``budget_average`` — the one
trailing-average rule shared by the forecast plan's H', the budget draft
and the budget rebalance.

Pure functions over ``(year, month) -> Decimal`` buckets — no db. The
pinned cases come from the TBD-849 review: an "active run" is the latest
data month plus every earlier data month at most 3 months before the
next; the divisor is the calendar-month span from the run's first month
to the window's last, capped at the lookback.
"""
from __future__ import annotations

from decimal import Decimal

from app.services.spending_service import budget_average, trend_average


def _m(*rows: tuple[int, int, int]) -> dict[tuple[int, int], Decimal]:
    return {(y, mo): Decimal(str(a)) for y, mo, a in rows}


def test_no_data_is_none():
    assert trend_average({}, (2026, 4), 12) is None
    assert budget_average({}, (2026, 4), 12, 12) is None


def test_sparse_old_row_is_dropped_from_the_run():
    """Review case: 50 in Jun 2025, 1000 in Mar and Apr 2026, window ending
    Apr, lookback 12. Jun→Mar is a 9-month gap, so the run is Mar–Apr only
    and the average is 2000/2 = 1000 — not 2050/11 = 186.36."""
    res = trend_average(
        _m((2025, 6, 50), (2026, 3, 1000), (2026, 4, 1000)),
        (2026, 4),
        12,
    )
    assert res == (Decimal("1000"), 2)


def test_daycare_started_last_months_averages_the_run_span():
    """1000 in each of Mar and Apr (started in March), window ending Apr,
    lookback 12: run is Mar–Apr, span 2 -> 1000, not 2000/12."""
    res = trend_average(
        _m((2026, 3, 1000), (2026, 4, 1000)), (2026, 4), 12
    )
    assert res == (Decimal("1000"), 2)


def test_quarterly_bill_stays_in_one_run():
    """300 each Jan, Apr, Jul, Oct — every gap is exactly 3 months, so all
    four months form one run spanning Jan–Dec -> 1200/12 = 100."""
    res = trend_average(
        _m(
            (2025, 1, 300), (2025, 4, 300),
            (2025, 7, 300), (2025, 10, 300),
        ),
        (2025, 12),
        12,
    )
    assert res == (Decimal("100"), 4)


def test_dormant_category_averages_down_not_away():
    """1000 in each of Jan–Mar then quiet, window ending Dec: the run is
    Jan–Mar but the trailing empty months still count -> 3000/12 = 250."""
    res = trend_average(
        _m((2025, 1, 1000), (2025, 2, 1000), (2025, 3, 1000)),
        (2025, 12),
        12,
    )
    assert res == (Decimal("250"), 3)


def test_gap_month_inside_the_run_counts_in_the_span():
    """Existing case, unchanged: 200 Feb + 400 Apr, window ending Apr.
    Feb→Apr is a 2-month gap (inside the run), so 600/3 = 200."""
    res = trend_average(_m((2026, 2, 200), (2026, 4, 400)), (2026, 4), 3)
    assert res == (Decimal("200"), 2)


def test_one_off_last_month_reports_a_single_month_run():
    """A lone 1200 last month: the helper's own divisor is the span (1),
    so the raw average is 1200 and run_months == 1 tells the caller it is
    looking at a one-off."""
    res = trend_average(_m((2025, 12, 1200)), (2025, 12), 12)
    assert res == (Decimal("1200"), 1)


def test_budget_average_dilutes_a_one_off_over_org_history():
    """Budget surfaces divide a lone-month run by
    ``min(lookback, org history months)`` — 1200 / 12 = 100 — and report
    that divisor as months_averaged so the copy can name it."""
    res = budget_average(_m((2025, 12, 1200)), (2025, 12), 12, 12)
    assert res == (Decimal("100"), 12)


def test_budget_average_lone_month_also_dilutes_mid_window():
    """A lone month is a one-off wherever it lands: 1200 in Nov with the
    window ending Dec still divides by the org-history divisor, not by
    the Nov–Dec span of 2."""
    res = budget_average(_m((2025, 11, 1200)), (2025, 12), 12, 12)
    assert res == (Decimal("100"), 12)


def test_budget_average_reports_the_span_for_multi_month_runs():
    """months_averaged is the divisor the total was spread over — the
    dormant category's 250 was averaged over 12 months, not 3."""
    res = budget_average(
        _m((2025, 1, 1000), (2025, 2, 1000), (2025, 3, 1000)),
        (2025, 12),
        12,
        12,
    )
    assert res == (Decimal("250"), 12)


def test_budget_average_none_for_empty():
    assert budget_average({}, (2026, 4), 3, 3) is None
