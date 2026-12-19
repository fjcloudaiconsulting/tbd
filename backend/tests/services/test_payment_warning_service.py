"""TBD-851: read-only detection of card payments (and other transfers) still
counted as income/expense, which double-counts card spend in forecasts and
budgets. Offline: in-memory sqlite.
"""
from __future__ import annotations

import datetime
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.models.account import Account, AccountType
from app.models.billing import BillingPeriod
from app.models.category import Category, CategoryType
from app.models.recurring import Frequency, RecurringTransaction
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.user import Organization
from app.services import payment_warning_service as svc

TODAY = datetime.date(2026, 5, 20)
D = Decimal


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
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _books(factory) -> dict:
    """EUR checking + EUR credit card, the two system payment categories and
    a normal expense one."""
    async with factory() as db:
        org = Organization(name="org", billing_cycle_day=1)
        db.add(org)
        await db.flush()
        checking = AccountType(org_id=org.id, name="Checking", slug="checking",
                               is_system=True)
        card_t = AccountType(org_id=org.id, name="Card", slug="credit_card",
                             is_system=True)
        db.add_all([checking, card_t])
        await db.flush()
        main = Account(org_id=org.id, name="Main", account_type_id=checking.id,
                       balance=D("1000.00"), currency="EUR")
        card = Account(org_id=org.id, name="Visa", account_type_id=card_t.id,
                       balance=D("0.00"), currency="EUR")
        usd = Account(org_id=org.id, name="USD", account_type_id=checking.id,
                      balance=D("0.00"), currency="USD")
        ccp = Category(org_id=org.id, name="Credit Card Payment",
                       slug="credit_card_payment", type=CategoryType.BOTH,
                       is_system=True)
        transfer = Category(org_id=org.id, name="Transfer", slug="transfer",
                            type=CategoryType.BOTH, is_system=True)
        food = Category(org_id=org.id, name="Food", slug="food",
                        type=CategoryType.EXPENSE)
        db.add_all([main, card, usd, ccp, transfer, food])
        db.add(BillingPeriod(org_id=org.id,
                             start_date=TODAY.replace(day=1), end_date=None))
        await db.commit()
        return {
            "org_id": org.id, "main": main.id, "card": card.id, "usd": usd.id,
            "ccp": ccp.id, "transfer": transfer.id, "food": food.id,
        }


def _tx(books, account_id, tx_type, amount, day, *, cat=None,
        status=TransactionStatus.SETTLED):
    return Transaction(
        org_id=books["org_id"], account_id=account_id, category_id=cat or books["food"],
        amount=D(amount), type=tx_type, status=status, date=day,
        settled_date=day if status == TransactionStatus.SETTLED else None,
        description="x", is_imported=False, is_manual_adjustment=False)


async def _warnings(factory, org_id):
    async with factory() as db:
        return await svc.find_payment_warnings(db, org_id, today=TODAY)


@pytest.mark.asyncio
async def test_an_unlinked_card_payment_pair_is_flagged(session_factory):
    books = await _books(session_factory)
    async with session_factory() as db:
        out = _tx(books, books["main"], TransactionType.EXPENSE, "250.00",
                  datetime.date(2026, 5, 10))
        into = _tx(books, books["card"], TransactionType.INCOME, "250.00",
                   datetime.date(2026, 5, 12))
        db.add_all([out, into])
        await db.commit()
        ids = (out.id, into.id)

    warnings = await _warnings(session_factory, books["org_id"])
    assert len(warnings) == 1
    w = warnings[0]
    assert w.kind == "unpaired_card_payment"
    assert w.amount == D("250.00")
    assert w.currency == "EUR"
    assert w.account_name == "Visa"
    assert w.expense_account_name == "Main"
    assert w.income_account_name == "Visa"
    assert (w.expense_id, w.income_id) == ids


@pytest.mark.asyncio
async def test_a_linked_transfer_pair_is_not_flagged(session_factory):
    """The same expense+card-income shape, properly linked as a transfer:
    neither leg is reportable, so nothing is counted and nothing warns."""
    books = await _books(session_factory)
    async with session_factory() as db:
        out = _tx(books, books["main"], TransactionType.EXPENSE, "250.00",
                  datetime.date(2026, 5, 10), cat=books["ccp"])
        into = _tx(books, books["card"], TransactionType.INCOME, "250.00",
                   datetime.date(2026, 5, 10), cat=books["ccp"])
        db.add_all([out, into])
        await db.flush()
        out.linked_transaction_id, into.linked_transaction_id = into.id, out.id
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_a_lone_card_refund_is_not_flagged(session_factory):
    """An income on the card with no matching expense elsewhere is a refund,
    not a payment — no pair to warn about."""
    books = await _books(session_factory)
    async with session_factory() as db:
        db.add(_tx(books, books["card"], TransactionType.INCOME, "75.00",
                   datetime.date(2026, 5, 10)))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_a_matching_amount_six_days_apart_is_not_flagged(session_factory):
    books = await _books(session_factory)
    async with session_factory() as db:
        db.add(_tx(books, books["main"], TransactionType.EXPENSE, "250.00",
                   datetime.date(2026, 5, 4)))
        db.add(_tx(books, books["card"], TransactionType.INCOME, "250.00",
                   datetime.date(2026, 5, 10)))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_a_pair_outside_the_window_is_not_flagged(session_factory):
    """Eff dates before today - 92d are out of scope (Feb 16 is 93 days
    before May 20)."""
    books = await _books(session_factory)
    async with session_factory() as db:
        db.add(_tx(books, books["main"], TransactionType.EXPENSE, "250.00",
                   datetime.date(2026, 2, 15)))
        db.add(_tx(books, books["card"], TransactionType.INCOME, "250.00",
                   datetime.date(2026, 2, 16)))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_a_transaction_on_a_payment_category_is_flagged(session_factory):
    books = await _books(session_factory)
    async with session_factory() as db:
        db.add(_tx(books, books["main"], TransactionType.EXPENSE, "80.00",
                   datetime.date(2026, 5, 10), cat=books["ccp"]))
        db.add(_tx(books, books["main"], TransactionType.INCOME, "40.00",
                   datetime.date(2026, 5, 11), cat=books["transfer"]))
        await db.commit()

    warnings = await _warnings(session_factory, books["org_id"])
    assert [w.kind for w in warnings] == [
        "transfer_category_counted", "transfer_category_counted"]
    assert {w.transaction_id for w in warnings} == {
        t.id for t in await _all_tx(session_factory, books)}
    assert {w.amount for w in warnings} == {D("80.00"), D("40.00")}
    assert {w.currency for w in warnings} == {"EUR"}


async def _all_tx(factory, books):
    from sqlalchemy import select as _sel
    async with factory() as db:
        return (
            await db.execute(
                _sel(Transaction).where(Transaction.org_id == books["org_id"])
            )
        ).scalars().all()


@pytest.mark.asyncio
async def test_a_paired_expense_categorized_payment_warns_once(session_factory):
    """Precedence: the expense leg sits on the Credit Card Payment category
    AND pairs with a card income — the warning is the pair, not a second
    transfer_category_counted row."""
    books = await _books(session_factory)
    async with session_factory() as db:
        db.add(_tx(books, books["main"], TransactionType.EXPENSE, "250.00",
                   datetime.date(2026, 5, 10), cat=books["ccp"]))
        db.add(_tx(books, books["card"], TransactionType.INCOME, "250.00",
                   datetime.date(2026, 5, 10), cat=books["ccp"]))
        await db.commit()

    warnings = await _warnings(session_factory, books["org_id"])
    assert [w.kind for w in warnings] == ["unpaired_card_payment"]


@pytest.mark.asyncio
async def test_a_pending_pair_is_flagged_too(session_factory):
    """Pending rows count toward totals today, so they warn too."""
    books = await _books(session_factory)
    async with session_factory() as db:
        db.add(_tx(books, books["main"], TransactionType.EXPENSE, "250.00",
                   datetime.date(2026, 5, 10),
                   status=TransactionStatus.PENDING))
        db.add(_tx(books, books["card"], TransactionType.INCOME, "250.00",
                   datetime.date(2026, 5, 10),
                   status=TransactionStatus.PENDING))
        await db.commit()

    warnings = await _warnings(session_factory, books["org_id"])
    assert [w.kind for w in warnings] == ["unpaired_card_payment"]


@pytest.mark.asyncio
async def test_a_currency_mismatch_is_not_flagged(session_factory):
    """The income lands on a USD credit card — right account type, wrong
    normalised currency, so no pair."""
    books = await _books(session_factory)
    async with session_factory() as db:
        card_t = (
            await db.execute(
                select(AccountType).where(
                    AccountType.org_id == books["org_id"],
                    AccountType.slug == "credit_card",
                )
            )
        ).scalar_one()
        usd_card = Account(org_id=books["org_id"], name="USD Visa",
                           account_type_id=card_t.id, balance=D("0.00"),
                           currency="USD")
        db.add(usd_card)
        await db.flush()
        db.add(_tx(books, books["main"], TransactionType.EXPENSE, "250.00",
                   datetime.date(2026, 5, 10)))
        db.add(_tx(books, usd_card.id, TransactionType.INCOME, "250.00",
                   datetime.date(2026, 5, 10)))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_an_active_expense_template_on_a_payment_category_is_flagged(
    session_factory,
):
    books = await _books(session_factory)
    async with session_factory() as db:
        db.add(RecurringTransaction(
            org_id=books["org_id"], account_id=books["main"],
            category_id=books["ccp"], description="Card payment",
            amount=D("300.00"), type="expense", frequency=Frequency.MONTHLY,
            next_due_date=datetime.date(2026, 6, 1), auto_settle=False,
            is_active=True))
        await db.commit()

    warnings = await _warnings(session_factory, books["org_id"])
    assert [w.kind for w in warnings] == ["recurring_not_transfer"]
    w = warnings[0]
    assert w.amount == D("300.00")
    assert w.description == "Card payment"
    assert w.recurring_id is not None


@pytest.mark.asyncio
async def test_a_transfer_template_on_a_payment_category_is_not_flagged(
    session_factory,
):
    """A recurring TRANSFER under Credit Card Payment is exactly right."""
    books = await _books(session_factory)
    async with session_factory() as db:
        db.add(RecurringTransaction(
            org_id=books["org_id"], account_id=books["main"],
            to_account_id=books["card"], category_id=books["ccp"],
            description="Card payment", amount=D("300.00"), type="transfer",
            frequency=Frequency.MONTHLY, next_due_date=datetime.date(2026, 6, 1),
            auto_settle=False, is_active=True))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_an_inactive_template_on_a_payment_category_is_not_flagged(
    session_factory,
):
    books = await _books(session_factory)
    async with session_factory() as db:
        db.add(RecurringTransaction(
            org_id=books["org_id"], account_id=books["main"],
            category_id=books["ccp"], description="Card payment",
            amount=D("300.00"), type="expense", frequency=Frequency.MONTHLY,
            next_due_date=datetime.date(2026, 6, 1), auto_settle=False,
            is_active=False))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


# ── Matcher scoping (review B2) ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_expense_on_another_card_is_not_paired(session_factory):
    """An expense on one card matching income on another is a card-to-card
    move, not the paid-from-the-bank shape — the expense side only takes
    non-liability accounts."""
    books = await _books(session_factory)
    async with session_factory() as db:
        card_t = (
            await db.execute(
                select(AccountType).where(
                    AccountType.org_id == books["org_id"],
                    AccountType.slug == "credit_card",
                )
            )
        ).scalar_one()
        amex = Account(org_id=books["org_id"], name="Amex",
                       account_type_id=card_t.id, balance=D("0.00"),
                       currency="EUR")
        db.add(amex)
        await db.flush()
        db.add(_tx(books, amex.id, TransactionType.EXPENSE, "250.00",
                   datetime.date(2026, 5, 10)))
        db.add(_tx(books, books["card"], TransactionType.INCOME, "250.00",
                   datetime.date(2026, 5, 10)))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_a_bank_bound_expense_is_not_paired(session_factory):
    """``_link_pair`` raises ``transaction_bound`` for a bound row, so it
    never reaches the matcher."""
    books = await _books(session_factory)
    async with session_factory() as db:
        # bound_bank_tx_id is a self-FK — it must point at a real row.
        bank_row = _tx(books, books["main"], TransactionType.EXPENSE, "1.00",
                       datetime.date(2026, 5, 9))
        db.add(bank_row)
        await db.flush()
        out = _tx(books, books["main"], TransactionType.EXPENSE, "250.00",
                  datetime.date(2026, 5, 10))
        out.bound_bank_tx_id = bank_row.id
        db.add(out)
        db.add(_tx(books, books["card"], TransactionType.INCOME, "250.00",
                   datetime.date(2026, 5, 10)))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_a_bank_bound_income_is_not_paired(session_factory):
    """The same exclusion on the income side: the expense is left
    unmatched and unwarned."""
    books = await _books(session_factory)
    async with session_factory() as db:
        into = _tx(books, books["card"], TransactionType.INCOME, "250.00",
                   datetime.date(2026, 5, 10))
        into.bind_prev_status = TransactionStatus.SETTLED
        db.add(into)
        db.add(_tx(books, books["main"], TransactionType.EXPENSE, "250.00",
                   datetime.date(2026, 5, 10)))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


# ── False positives (review B4) ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_payment_category_needs_an_active_card_in_currency(
    session_factory,
):
    """A credit_card_payment row in a currency with no active card is just
    a category name, not a misbooked card payment."""
    books = await _books(session_factory)
    async with session_factory() as db:
        (await db.get(Account, books["card"])).is_active = False
        db.add(_tx(books, books["main"], TransactionType.EXPENSE, "80.00",
                   datetime.date(2026, 5, 10), cat=books["ccp"]))
        db.add(_tx(books, books["usd"], TransactionType.EXPENSE, "30.00",
                   datetime.date(2026, 5, 10), cat=books["ccp"]))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_transfer_category_needs_another_account_in_currency(
    session_factory,
):
    """A transfer-category row in a currency the org holds on exactly one
    active account has nowhere to transfer to — no warning."""
    books = await _books(session_factory)
    async with session_factory() as db:
        (await db.get(Account, books["card"])).is_active = False
        db.add(_tx(books, books["main"], TransactionType.EXPENSE, "80.00",
                   datetime.date(2026, 5, 10), cat=books["transfer"]))
        # USD has exactly one account too — same rule applies.
        db.add(_tx(books, books["usd"], TransactionType.EXPENSE, "30.00",
                   datetime.date(2026, 5, 10), cat=books["transfer"]))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_recurring_payment_category_needs_an_active_card_in_currency(
    session_factory,
):
    books = await _books(session_factory)
    async with session_factory() as db:
        (await db.get(Account, books["card"])).is_active = False
        db.add(RecurringTransaction(
            org_id=books["org_id"], account_id=books["main"],
            category_id=books["ccp"], description="Card payment",
            amount=D("300.00"), type="expense", frequency=Frequency.MONTHLY,
            next_due_date=datetime.date(2026, 6, 1), auto_settle=False,
            is_active=True))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


@pytest.mark.asyncio
async def test_recurring_transfer_category_needs_another_account_in_currency(
    session_factory,
):
    books = await _books(session_factory)
    async with session_factory() as db:
        (await db.get(Account, books["card"])).is_active = False
        db.add(RecurringTransaction(
            org_id=books["org_id"], account_id=books["main"],
            category_id=books["transfer"], description="Monthly move",
            amount=D("300.00"), type="expense", frequency=Frequency.MONTHLY,
            next_due_date=datetime.date(2026, 6, 1), auto_settle=False,
            is_active=True))
        await db.commit()

    assert await _warnings(session_factory, books["org_id"]) == []


# ── Route gating ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_payment_warnings_follows_the_forecast_gate(session_factory):
    """``GET /api/v1/forecast/payment-warnings`` carries the same handler-level
    ``Feature.FORECAST`` dependency as ``GET /api/v1/forecast``: with the
    org preference off it 404s, on it 200s — and ``/account-balances`` is
    unaffected either way."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.database import get_db
    from app.deps import get_current_user, get_session_factory
    from app.models.settings import OrgSetting
    from app.models.user import Role, User
    from app.routers.forecast import router as forecast_router
    from app.security import hash_password
    from app.services.feature_gate import Feature, org_preference_key

    books = await _books(session_factory)
    async with session_factory() as db:
        admin = User(
            org_id=books["org_id"], username="pw-admin",
            email="pw-admin@example.com", password_hash=hash_password("pw-1234567"),
            role=Role.ADMIN, is_superadmin=False, is_active=True,
            email_verified=True,
        )
        db.add(admin)
        await db.commit()
        admin_id = admin.id

    app = FastAPI()

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as s:
            yield s

    async def override_user() -> User:
        async with session_factory() as db:
            return await db.get(User, admin_id)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_current_user] = override_user
    app.include_router(forecast_router)

    with TestClient(app) as client:
        assert client.get("/api/v1/forecast/payment-warnings").status_code == 200
        async with session_factory() as db:
            db.add(OrgSetting(
                org_id=books["org_id"],
                key=org_preference_key(Feature.FORECAST), value="off"))
            await db.commit()
        assert client.get("/api/v1/forecast/payment-warnings").status_code == 404
        assert client.get("/api/v1/forecast").status_code == 404
        # The deliberately ungated sibling is untouched.
        assert client.get("/api/v1/forecast/account-balances").status_code == 200
