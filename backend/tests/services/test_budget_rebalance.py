"""LAI.3 — Smart Budget Rebalance service tests.

Covers the public ``suggest_rebalance`` entry point in
``budget_rebalance_service``. The dispatch substrate
(``call_llm_structured``) is patched at the module boundary so these
tests are completely offline.

The LLM is demoted to a PRIORITY ordering + narrative; the deterministic
allocator computes every money movement and conserves the total. Dispatch
failures fall back to the deterministic baseline rather than aborting.

Cases:
- No current-period budgets → ``empty_no_budgets``.
- Budgets exist but no settled history → ``empty_no_history``.
- Happy path: LLM ranks the overspending category → ``ok`` + a zero-sum
  reallocation (surplus moved into the deficit).
- LLM returns an unknown ``category_id`` in its priority → the id is
  filtered out; the deterministic allocation still runs (drift is not fatal).
- ``NoRoutingConfigured`` from the dispatch layer → deterministic fallback.
- ``StructuredOutputError`` (retry budget exhausted) → deterministic fallback.
- Inputs to the prompt are aggregates only — no raw transaction data
  leaks into the message payload.
"""
from __future__ import annotations

import base64
import datetime
import os
from collections.abc import AsyncIterator
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from dateutil.relativedelta import relativedelta
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.config import settings as app_settings
from app.models import Base
from app.models.billing import BillingPeriod
from app.models.budget import Budget
from app.models.category import Category, CategoryType
from app.models.transaction import (
    Transaction,
    TransactionStatus,
    TransactionType,
)
from app.models.user import Organization, Role, User
from app.services import budget_rebalance_service
from app.services.ai_dispatch import (
    NoRoutingConfigured,
    StructuredDispatchResult,
)
from app.services.ai_providers.base import (
    StructuredOutputError,
    StructuredResponse,
)


# ---------- fixtures --------------------------------------------------


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(Engine, "connect")
    def _fk_on(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db(session_factory):
    async with session_factory() as session:
        yield session


@pytest.fixture(autouse=True)
def _set_ai_key(monkeypatch):
    monkeypatch.setattr(
        app_settings,
        "ai_credential_encryption_key",
        base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
    )
    monkeypatch.setattr(
        app_settings, "ai_credential_encryption_key_prev", ""
    )


@pytest_asyncio.fixture
async def org(db: AsyncSession) -> Organization:
    o = Organization(name="Acme", billing_cycle_day=1)
    db.add(o)
    await db.commit()
    return o


@pytest_asyncio.fixture
async def user(db: AsyncSession, org: Organization) -> User:
    u = User(
        org_id=org.id,
        username="owner",
        email="owner@example.com",
        password_hash="x" * 64,
        role=Role.OWNER,
    )
    db.add(u)
    await db.commit()
    return u


@pytest_asyncio.fixture
async def period(db: AsyncSession, org: Organization) -> BillingPeriod:
    today = datetime.date.today()
    p = BillingPeriod(org_id=org.id, start_date=today.replace(day=1))
    db.add(p)
    await db.commit()
    return p


@pytest_asyncio.fixture
async def categories(
    db: AsyncSession, org: Organization
) -> dict[str, Category]:
    groceries = Category(
        org_id=org.id,
        name="Groceries",
        type=CategoryType.EXPENSE,
        parent_id=None,
    )
    dining = Category(
        org_id=org.id,
        name="Dining",
        type=CategoryType.EXPENSE,
        parent_id=None,
    )
    db.add_all([groceries, dining])
    await db.commit()
    return {"groceries": groceries, "dining": dining}


@pytest_asyncio.fixture
async def budgets(
    db: AsyncSession,
    org: Organization,
    period: BillingPeriod,
    categories: dict[str, Category],
) -> dict[str, Budget]:
    g = Budget(
        org_id=org.id,
        category_id=categories["groceries"].id,
        amount=Decimal("400.00"),
        period_start=period.start_date,
        period_end=period.end_date,
    )
    d = Budget(
        org_id=org.id,
        category_id=categories["dining"].id,
        amount=Decimal("200.00"),
        period_start=period.start_date,
        period_end=period.end_date,
    )
    db.add_all([g, d])
    await db.commit()
    return {"groceries": g, "dining": d}


async def _seed_account(db: AsyncSession, org: Organization, user: User):
    """Minimal account row so we can insert transactions."""
    from app.models.account import Account, AccountType

    at = AccountType(org_id=org.id, name="Checking", slug="checking")
    db.add(at)
    await db.flush()
    acct = Account(
        org_id=org.id,
        account_type_id=at.id,
        name="checking",
        balance=Decimal("1000.00"),
        currency="USD",
    )
    db.add(acct)
    await db.commit()
    return acct


async def _seed_history(
    db: AsyncSession,
    *,
    org: Organization,
    user: User,
    category: Category,
    amount: Decimal,
    settled: datetime.date,
    date: datetime.date | None = None,
):
    """Seed a settled expense.

    ``date`` defaults to ``settled`` (purchase == settlement). Pass a
    distinct ``date`` to exercise the cash-basis bucketing path where the
    purchase month and the settled month differ.
    """
    acct = await _seed_account(db, org, user)
    tx = Transaction(
        org_id=org.id,
        account_id=acct.id,
        category_id=category.id,
        description="x",
        amount=amount,
        type=TransactionType.EXPENSE,
        status=TransactionStatus.SETTLED,
        settled_date=settled,
        date=date if date is not None else settled,
    )
    db.add(tx)
    await db.commit()


# ---------- empty paths ----------------------------------------------


@pytest.mark.asyncio
async def test_no_budgets_returns_empty_no_budgets(
    db: AsyncSession, org: Organization, user: User, period: BillingPeriod
):
    out = await budget_rebalance_service.suggest_rebalance(db, org_id=org.id)
    assert out.status == "empty_no_budgets"
    assert out.suggestions == []


@pytest.mark.asyncio
async def test_budgets_but_no_history_returns_empty_no_history(
    db: AsyncSession,
    org: Organization,
    user: User,
    period: BillingPeriod,
    budgets,
):
    out = await budget_rebalance_service.suggest_rebalance(db, org_id=org.id)
    assert out.status == "empty_no_history"
    assert out.suggestions == []


# ---------- happy path ------------------------------------------------


def _make_structured_result(parsed: dict) -> StructuredDispatchResult:
    return StructuredDispatchResult(
        response=StructuredResponse(
            parsed=parsed,
            raw_text="{}",
            prompt_tokens=10,
            completion_tokens=20,
            model="gpt-4o-mini",
            retries_used=0,
        ),
        ledger_id=1,
    )


async def _seed_reallocation_scenario(db, org, user, categories):
    """Groceries projected to OVERSPEND (deficit), Dining with surplus.

    Groceries: budget 400, 3-month total 1350 → avg 450 → projected 450 →
    deficit 50. Dining: budget 200, 3-month total 300 → avg 100 →
    projected 100 → surplus 100. A zero-sum rebalance moves 50 of
    Dining's surplus into Groceries.
    """
    today = datetime.date.today()
    last_month = today.replace(day=1) - datetime.timedelta(days=1)
    # One row before the window so the org's history spans the full
    # lookback and the divisor stays at its width (3) — without it the
    # org has one month of history and the average divides by 1.
    await _seed_history(
        db, org=org, user=user, category=categories["groceries"],
        amount=Decimal("10.00"),
        settled=today.replace(day=1) - relativedelta(months=4),
    )
    await _seed_history(
        db, org=org, user=user, category=categories["groceries"],
        amount=Decimal("1350.00"), settled=last_month,
    )
    await _seed_history(
        db, org=org, user=user, category=categories["dining"],
        amount=Decimal("300.00"), settled=last_month,
    )


@pytest.mark.asyncio
async def test_happy_path_returns_zero_sum_reallocation(
    db: AsyncSession,
    org: Organization,
    user: User,
    period: BillingPeriod,
    categories,
    budgets,
):
    """LLM ranks the overspending category → deterministic zero-sum plan."""
    await _seed_reallocation_scenario(db, org, user, categories)

    captured_messages: list[list[dict]] = []

    async def fake_call(
        *args, messages, response_schema, feature_key, org_id, **kw
    ):
        captured_messages.append(messages)
        return _make_structured_result(
            {
                "summary": "Move money to groceries; you consistently overspend.",
                "priority": [categories["groceries"].id],
                "reasoning": [
                    {
                        "category_id": categories["groceries"].id,
                        "text": "Trailing 3-month spend is well above the limit.",
                    }
                ],
            }
        )

    with patch(
        "app.services.budget_rebalance_service.call_llm_structured",
        side_effect=fake_call,
    ):
        out = await budget_rebalance_service.suggest_rebalance(
            db, org_id=org.id
        )

    assert out.status == "ok"
    assert out.is_balanced is True
    assert out.summary.startswith("Move money to groceries")
    # Conservation across the two budgets (400 + 200 == 600).
    assert out.total_budget == Decimal("600.00")
    assert out.total_suggested == Decimal("600.00")
    assert out.uncovered_overspend == Decimal("0.00")

    assert len(out.suggestions) == 2
    g_sugg = next(
        s for s in out.suggestions
        if s.category_id == categories["groceries"].id
    )
    assert g_sugg.suggested_amount == Decimal("450.00")
    assert g_sugg.current_amount == Decimal("400.00")
    assert g_sugg.delta_amount == Decimal("50.00")
    d_sugg = next(
        s for s in out.suggestions
        if s.category_id == categories["dining"].id
    )
    assert d_sugg.suggested_amount == Decimal("150.00")
    assert d_sugg.delta_amount == Decimal("-50.00")

    # Aggregates-only: prompt must NOT carry raw transaction text. The
    # _seed_history call above set description="x"; that string must
    # not appear anywhere in the message payload.
    flat = " ".join(
        m.get("content", "") for ms in captured_messages for m in ms
    )
    assert "description" not in flat.lower()
    # The trailing-spend aggregate (last_3mo_avg) for groceries is
    # $1350 / 3 = $450. The aggregate MUST be in the prompt.
    assert "450.0" in flat or "450" in flat


# ---------- defense-in-depth: unknown category_id --------------------


@pytest.mark.asyncio
async def test_unknown_category_id_in_priority_is_filtered(
    db: AsyncSession,
    org: Organization,
    user: User,
    period: BillingPeriod,
    categories,
    budgets,
):
    """LLM ranks a category_id that is NOT in the org's budget set.

    Drift is no longer fatal: ``_parse_ai_guidance`` drops the unknown id
    and the deterministic allocator still runs. Since the allocator only
    ever operates on the org's own facts, a hallucinated id can never
    reach the output — the deficit is still covered largest-need-first.
    """
    await _seed_reallocation_scenario(db, org, user, categories)

    async def fake_call(*args, **kw):
        return _make_structured_result(
            {
                "summary": "drift",
                # 99999 is NOT a real category for this org.
                "priority": [99999],
                "reasoning": [
                    {"category_id": 99999, "text": "I am hallucinating."}
                ],
            }
        )

    with patch(
        "app.services.budget_rebalance_service.call_llm_structured",
        side_effect=fake_call,
    ):
        out = await budget_rebalance_service.suggest_rebalance(
            db, org_id=org.id
        )

    assert out.status == "ok"
    assert out.is_balanced is True
    # The hallucinated id never appears in the (org-scoped) suggestions.
    assert all(s.category_id != 99999 for s in out.suggestions)
    # The real deficit (groceries) is still covered deterministically.
    g_sugg = next(
        s for s in out.suggestions
        if s.category_id == categories["groceries"].id
    )
    assert g_sugg.suggested_amount == Decimal("450.00")
    assert out.total_suggested == out.total_budget == Decimal("600.00")


# ---------- LLM unavailable paths ------------------------------------


@pytest.mark.asyncio
async def test_no_routing_falls_back_to_deterministic(
    db: AsyncSession,
    org: Organization,
    user: User,
    period: BillingPeriod,
    categories,
    budgets,
):
    """No AI routing configured → the rebalance still works offline.

    The deterministic allocator covers the deficit largest-need-first and
    conserves the total; the LLM's priority guidance is simply empty.
    """
    await _seed_reallocation_scenario(db, org, user, categories)

    async def fake_call(*args, **kw):
        raise NoRoutingConfigured()

    with patch(
        "app.services.budget_rebalance_service.call_llm_structured",
        side_effect=fake_call,
    ):
        out = await budget_rebalance_service.suggest_rebalance(
            db, org_id=org.id
        )

    assert out.status == "ok"
    assert out.is_balanced is True
    assert out.total_suggested == out.total_budget == Decimal("600.00")
    g_sugg = next(
        s for s in out.suggestions
        if s.category_id == categories["groceries"].id
    )
    assert g_sugg.suggested_amount == Decimal("450.00")


@pytest.mark.asyncio
async def test_structured_output_exhausted_falls_back_to_deterministic(
    db: AsyncSession,
    org: Organization,
    user: User,
    period: BillingPeriod,
    categories,
    budgets,
):
    """Retry budget exhausted → deterministic fallback, still balanced."""
    await _seed_reallocation_scenario(db, org, user, categories)

    async def fake_call(*args, **kw):
        raise StructuredOutputError("STATUS_ERROR_STRUCTURED_OUTPUT")

    with patch(
        "app.services.budget_rebalance_service.call_llm_structured",
        side_effect=fake_call,
    ):
        out = await budget_rebalance_service.suggest_rebalance(
            db, org_id=org.id
        )

    assert out.status == "ok"
    assert out.is_balanced is True
    assert out.total_suggested == out.total_budget == Decimal("600.00")


# ---------- contract: no auto-apply -----------------------------------


@pytest.mark.asyncio
async def test_service_never_mutates_budgets(
    db: AsyncSession,
    org: Organization,
    user: User,
    period: BillingPeriod,
    categories,
    budgets,
):
    """The service is read-only: even on the ``ok`` path, the budget
    rows must not be mutated. Application is the frontend's job, via
    the existing budget update endpoints.
    """
    today = datetime.date.today()
    last_month = today.replace(day=1) - datetime.timedelta(days=1)
    await _seed_history(
        db,
        org=org,
        user=user,
        category=categories["groceries"],
        amount=Decimal("100.00"),
        settled=last_month,
    )

    before_groceries = budgets["groceries"].amount
    before_dining = budgets["dining"].amount

    async def fake_call(*args, **kw):
        return _make_structured_result(
            {
                "summary": "shift",
                "suggestions": [
                    {
                        "category_id": categories["groceries"].id,
                        "suggested_amount": 999.0,
                        "reasoning": "test",
                    }
                ],
            }
        )

    with patch(
        "app.services.budget_rebalance_service.call_llm_structured",
        side_effect=fake_call,
    ):
        await budget_rebalance_service.suggest_rebalance(db, org_id=org.id)

    await db.refresh(budgets["groceries"])
    await db.refresh(budgets["dining"])
    assert budgets["groceries"].amount == before_groceries
    assert budgets["dining"].amount == before_dining


# ---------- cash-basis (settled-date) bucketing ----------------------


@pytest.mark.asyncio
async def test_history_is_bucketed_by_settled_date_not_purchase_date(
    db: AsyncSession,
    org: Organization,
    user: User,
    period: BillingPeriod,
    categories,
    budgets,
):
    """GBLT regression: ``_gather_facts`` must bucket settled card history by
    the settlement date, not the raw purchase ``date``.

    Seeds a SETTLED card expense whose purchase ``date`` falls in the month
    BEFORE the 3-month rollup's lower bound (so a raw
    ``Transaction.date >= three_mo_lower`` filter would EXCLUDE it), but
    whose ``settled_date`` lands squarely INSIDE the rollup window. The
    spend MUST be summed in by its settled month. (A non-card row buckets on
    its own ``date``, so only a card exercises this path.)

    Reverting ``_gather_facts`` to ``Transaction.date >= three_mo_lower``
    drops this row entirely → the trailing-spend aggregate falls to 0
    and this assertion fails.
    """
    today = datetime.date.today()
    current_month_start = today.replace(day=1)
    period_start = period.start_date
    three_mo_upper = min(current_month_start, period_start)
    three_mo_lower = three_mo_upper - relativedelta(months=3)

    # settled_date sits inside [three_mo_lower, three_mo_upper): one month
    # into the window. Purchase date sits one month BEFORE three_mo_lower
    # (outside the window). They are in different months.
    settled_inside = three_mo_lower + relativedelta(months=1)
    purchase_before = three_mo_lower - relativedelta(months=1)
    assert purchase_before < three_mo_lower <= settled_inside < three_mo_upper

    # One row before the window so the org's history spans the full
    # lookback and the divisor stays at its width (3).
    await _seed_history(
        db,
        org=org,
        user=user,
        category=categories["groceries"],
        amount=Decimal("10.00"),
        settled=purchase_before,
    )

    # The GBLT is a card purchase: only a card row buckets by settled date.
    from app.models.account import Account, AccountType

    card_type = AccountType(org_id=org.id, name="Card", slug="credit_card", is_system=True)
    db.add(card_type)
    await db.flush()
    card = Account(org_id=org.id, account_type_id=card_type.id, name="card",
                   balance=Decimal("0"), currency="USD")
    db.add(card)
    await db.flush()
    db.add(Transaction(
        org_id=org.id,
        account_id=card.id,
        category_id=categories["groceries"].id,
        description="x",
        amount=Decimal("300.00"),
        type=TransactionType.EXPENSE,
        status=TransactionStatus.SETTLED,
        settled_date=settled_inside,
        date=purchase_before,
    ))
    await db.commit()

    captured_payloads: list[dict] = []

    async def fake_call(*args, messages, **kw):
        for m in messages:
            content = m.get("content", "")
            marker = "AGGREGATES:\n"
            if marker in content:
                import json as _json

                json_blob = content.split(marker, 1)[1].strip()
                captured_payloads.append(_json.loads(json_blob))
        return _make_structured_result({"summary": "ok", "suggestions": []})

    with patch(
        "app.services.budget_rebalance_service.call_llm_structured",
        side_effect=fake_call,
    ):
        out = await budget_rebalance_service.suggest_rebalance(
            db, org_id=org.id
        )

    # If history bucketed by raw purchase date, the row would be excluded
    # entirely and the service would short-circuit to empty_no_history.
    assert out.status == "ok", (
        "settled card expense must register as history when bucketed by its "
        f"settled date; got status={out.status}"
    )
    assert captured_payloads, "expected the prompt to carry an aggregates payload"
    cats = captured_payloads[0]["categories"]
    by_id = {c["category_id"]: c for c in cats}
    g_id = categories["groceries"].id
    assert g_id in by_id
    # $300 settled inside the 3-month window → avg = 300 / 3 = 100.
    assert by_id[g_id]["last_3mo_avg_actual"] == pytest.approx(100.0), (
        "groceries trailing-spend avg must reflect the settled-date "
        f"bucketing; got {by_id[g_id]['last_3mo_avg_actual']}"
    )


# ---------- parent/child rollup correctness --------------------------


@pytest.mark.asyncio
async def test_child_with_own_budget_is_not_double_counted_via_parent(
    db: AsyncSession,
    org: Organization,
    user: User,
    period: BillingPeriod,
):
    """When a parent category AND its child BOTH have budgets, the
    child's transactions must NOT roll up into the parent's facts row
    (otherwise the same dollars are counted in both rows).

    Seeds: Housing (parent, $2000 budget), Rent (child of Housing,
    $1500 budget). $1000 of expenses settled on Rent last month.

    Expected: in the prompt, Rent's avg appears in Rent's facts row
    (~333/mo); Housing's facts row sees $0 (Housing itself has no
    transactions and Rent's are absorbed into Rent's own row).
    """
    today = datetime.date.today()
    last_month = today.replace(day=1) - datetime.timedelta(days=1)

    housing = Category(
        org_id=org.id, name="Housing", type=CategoryType.EXPENSE, parent_id=None,
    )
    db.add(housing)
    await db.commit()
    rent = Category(
        org_id=org.id, name="Rent", type=CategoryType.EXPENSE, parent_id=housing.id,
    )
    db.add(rent)
    await db.commit()

    db.add_all([
        Budget(
            org_id=org.id, category_id=housing.id,
            amount=Decimal("2000.00"),
            period_start=period.start_date, period_end=period.end_date,
        ),
        Budget(
            org_id=org.id, category_id=rent.id,
            amount=Decimal("1500.00"),
            period_start=period.start_date, period_end=period.end_date,
        ),
    ])
    await db.commit()

    await _seed_history(
        db, org=org, user=user, category=rent,
        amount=Decimal("1000.00"), settled=last_month,
    )

    captured_payloads: list[dict] = []

    async def fake_call(*args, messages, **kw):
        # The user-content message carries the aggregates as JSON after
        # an "AGGREGATES:\n" marker. Parse with json.loads — strict.
        for m in messages:
            content = m.get("content", "")
            marker = "AGGREGATES:\n"
            if marker in content:
                json_blob = content.split(marker, 1)[1].strip()
                import json as _json
                captured_payloads.append(_json.loads(json_blob))
        return _make_structured_result(
            {"summary": "ok", "suggestions": []}
        )

    with patch(
        "app.services.budget_rebalance_service.call_llm_structured",
        side_effect=fake_call,
    ):
        await budget_rebalance_service.suggest_rebalance(db, org_id=org.id)

    assert captured_payloads, "expected the prompt to carry an aggregates payload"
    cats = captured_payloads[0]["categories"]
    by_id = {c["category_id"]: c for c in cats}
    assert housing.id in by_id and rent.id in by_id
    # Rent's 3mo avg should reflect the $1000 settled last month.
    assert by_id[rent.id]["last_3mo_avg_actual"] > 0
    # Housing's 3mo avg must be ZERO — its only would-be source is
    # Rent's transactions, which now belong to Rent's own row.
    assert by_id[housing.id]["last_3mo_avg_actual"] == 0.0, (
        f"Housing row should not double-count Rent's transactions; "
        f"got {by_id[housing.id]['last_3mo_avg_actual']}"
    )


@pytest.mark.asyncio
async def test_unbudgeted_child_still_rolls_up_into_parent(
    db: AsyncSession,
    org: Organization,
    user: User,
    period: BillingPeriod,
):
    """When the child has NO budget of its own, the parent's facts
    row should include the child's transactions. This pins the
    rollup-for-unbudgeted-children behavior that the duplicate-skip
    guard must not break.
    """
    today = datetime.date.today()
    last_month = today.replace(day=1) - datetime.timedelta(days=1)

    housing = Category(
        org_id=org.id, name="Housing", type=CategoryType.EXPENSE, parent_id=None,
    )
    db.add(housing)
    await db.commit()
    rent = Category(
        org_id=org.id, name="Rent", type=CategoryType.EXPENSE, parent_id=housing.id,
    )
    db.add(rent)
    await db.commit()

    # Parent ONLY has a budget; child does not.
    db.add(Budget(
        org_id=org.id, category_id=housing.id,
        amount=Decimal("2000.00"),
        period_start=period.start_date, period_end=period.end_date,
    ))
    await db.commit()

    await _seed_history(
        db, org=org, user=user, category=rent,
        amount=Decimal("900.00"), settled=last_month,
    )

    captured_payloads: list[dict] = []

    async def fake_call(*args, messages, **kw):
        for m in messages:
            content = m.get("content", "")
            if "categories" in content and "category_id" in content:
                import ast, re
                match = re.search(r"\{.*\}", content, re.DOTALL)
                if match:
                    captured_payloads.append(ast.literal_eval(match.group()))
        return _make_structured_result(
            {"summary": "ok", "suggestions": []}
        )

    with patch(
        "app.services.budget_rebalance_service.call_llm_structured",
        side_effect=fake_call,
    ):
        await budget_rebalance_service.suggest_rebalance(db, org_id=org.id)

    cats = captured_payloads[0]["categories"]
    by_id = {c["category_id"]: c for c in cats}
    assert housing.id in by_id
    # Rent has no own facts row (no budget on Rent).
    assert rent.id not in by_id
    # Housing's facts row picks up Rent's $900 last month.
    assert by_id[housing.id]["last_3mo_avg_actual"] > 0


# ---------- active-run trailing average -------------------------------


@pytest.mark.asyncio
async def test_active_run_average_for_a_recently_started_category(
    db: AsyncSession,
    org: Organization,
    user: User,
    period: BillingPeriod,
    categories,
    budgets,
):
    """Daycare that started two months ago at $1000/month: the active run
    is those two months, so the trailing average is $1000 — not $2000
    spread over the org's history divisor ($666.67)."""
    today = datetime.date.today()
    last_month = today.replace(day=1) - datetime.timedelta(days=1)
    month_before = last_month.replace(day=1) - datetime.timedelta(days=1)
    for d in (month_before, last_month):
        await _seed_history(
            db, org=org, user=user, category=categories["groceries"],
            amount=Decimal("1000.00"), settled=d,
        )
    # Older than the lookback window but inside org history, so the
    # divisor is 3 and the old rule would have produced 2000/3.
    await _seed_history(
        db, org=org, user=user, category=categories["groceries"],
        amount=Decimal("10.00"),
        settled=today.replace(day=1) - relativedelta(months=4),
    )

    captured_payloads: list[dict] = []

    async def fake_call(*args, messages, **kw):
        for m in messages:
            content = m.get("content", "")
            marker = "AGGREGATES:\n"
            if marker in content:
                import json as _json

                json_blob = content.split(marker, 1)[1].strip()
                captured_payloads.append(_json.loads(json_blob))
        return _make_structured_result({"summary": "ok", "suggestions": []})

    with patch(
        "app.services.budget_rebalance_service.call_llm_structured",
        side_effect=fake_call,
    ):
        await budget_rebalance_service.suggest_rebalance(db, org_id=org.id)

    assert captured_payloads, "expected the prompt to carry an aggregates payload"
    by_id = {c["category_id"]: c for c in captured_payloads[0]["categories"]}
    g_id = categories["groceries"].id
    assert by_id[g_id]["last_3mo_avg_actual"] == pytest.approx(1000.0), (
        "a 2-month active run divides by its span (2), not the org's "
        f"history divisor; got {by_id[g_id]['last_3mo_avg_actual']}"
    )
