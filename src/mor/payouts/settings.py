"""How and where a merchant is paid (docs/design-payouts.md §4): its terms and its
destination, set by staff, and what paying in a currency takes. Each is append-only, the
newest in force. Never commits."""

import random
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from postgresql_kit.rows import fetch_all, fetch_one, maybe_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import (
    MerchantId,
    MerchantPayoutDestinationId,
    MerchantPayoutTermsId,
    RailAccountId,
    new_uuid7,
)
from mor.merchants.records import KybState
from mor.messaging.facts import MerchantPayoutDueV1
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.records import (
    Destination,
    PayoutCurrency,
    PayoutMethod,
    PayoutRail,
    PayoutTerms,
)
from mor.sealed import SecretKeys, seal


MOST_RESERVE_BPS = 1000
_ACCOUNT_NUMBER = re.compile(r"[0-9A-Z]{6,34}")  # an IBAN has at most 34


@dataclass(frozen=True)
class LockedPayee:
    """The merchant, under its lock to the end of the transaction. Made only by
    `lock_payee`."""

    merchant_id: MerchantId
    kyb_state: KybState


async def lock_payee(conn: Connection, merchant_id: MerchantId) -> LockedPayee | None:
    """None: there is no such merchant. `FOR NO KEY UPDATE`, as `lock_merchant` and for
    its reason: an order that names the merchant need not wait."""
    kyb_state = await maybe_value(
        conn,
        "SELECT kyb_state FROM merchant WHERE id = %(merchant)s FOR NO KEY UPDATE",
        {"merchant": merchant_id},
        KybState,
    )
    if kyb_state is None:
        return None
    return LockedPayee(merchant_id, kyb_state)


# --- what paying in a currency takes ------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _CurrencyRow:
    currency: Currency
    method: PayoutMethod
    minimum_minor: int
    transfer_fee_minor: int


async def payout_currencies(conn: Connection) -> dict[Currency, PayoutCurrency]:
    """Those a merchant can be paid in."""
    rows = await fetch_all(
        conn,
        """
        SELECT c.currency, c.method, c.minimum_minor, c.transfer_fee_minor
        FROM payout_currency c
        WHERE NOT EXISTS (SELECT 1 FROM payout_currency later
                          WHERE later.currency = c.currency AND later.number > c.number)
        ORDER BY c.currency, c.number
        """,
        {},
        _CurrencyRow,
    )
    found: dict[Currency, PayoutCurrency] = {}
    for row in rows:
        found[row.currency] = PayoutCurrency(
            row.method,
            Money(row.minimum_minor, row.currency),
            Money(row.transfer_fee_minor, row.currency),
        )
    return found


@dataclass(frozen=True)
class _RailRow:
    rail_account_id: RailAccountId | None
    most_per_transfer_minor: int | None


async def payout_rail(conn: Connection, currency: Currency) -> PayoutRail | None:
    """None: no rail of ours sends it yet."""
    row = await fetch_one(
        conn,
        """
        SELECT rail_account_id, most_per_transfer_minor FROM payout_currency
        WHERE currency = %(currency)s ORDER BY number DESC LIMIT 1
        """,
        {"currency": currency},
        _RailRow,
    )
    if row is None or row.rail_account_id is None:
        return None
    most = row.most_per_transfer_minor
    return PayoutRail(
        row.rail_account_id, None if most is None else Money(most, currency)
    )


async def set_payout_currency(
    conn: Connection,
    new: PayoutCurrency,
    rail: PayoutRail | None,
    actor: Actor,
    now: datetime,
) -> None:
    """In force from now on. Its primary key refuses one of two set at once."""
    before = await maybe_value(
        conn,
        "SELECT number FROM payout_currency WHERE currency = %(currency)s"
        " ORDER BY number DESC LIMIT 1",
        {"currency": new.minimum.currency},
        int,
    )
    most = None if rail is None else rail.most_per_transfer
    await conn.execute(
        """
        INSERT INTO payout_currency
          (currency, number, method, minimum_minor, transfer_fee_minor,
           rail_account_id, most_per_transfer_minor, created_at, actor_kind, actor_id)
        VALUES (%(currency)s, %(number)s, %(method)s, %(minimum)s, %(fee)s, %(rail)s,
                %(most)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "currency": new.minimum.currency,
            "number": 1 if before is None else before + 1,
            "method": new.method,
            "minimum": new.minimum.amount_minor,
            "fee": new.transfer_fee.amount_minor,
            "rail": None if rail is None else rail.account_id,
            "most": None if most is None else most.amount_minor,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )


# --- a merchant's terms --------------------------------------------------------------


async def payout_terms(conn: Connection, merchant_id: MerchantId) -> PayoutTerms | None:
    return await fetch_one(
        conn,
        """
        SELECT id, number, reserve_bps FROM merchant_payout_terms
        WHERE merchant_id = %(merchant)s ORDER BY number DESC LIMIT 1
        """,
        {"merchant": merchant_id},
        PayoutTerms,
    )


async def set_payout_terms(
    conn: Connection,
    payee: LockedPayee,
    number: int,
    reserve_bps: int,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> bool:
    """`number` is the one the person was shown as the next. False: terms were set
    meanwhile, by a second click or by someone else."""
    before = await payout_terms(conn, payee.merchant_id)
    if number != (1 if before is None else before.number + 1):
        return False
    await conn.execute(
        """
        INSERT INTO merchant_payout_terms
          (id, merchant_id, number, reserve_bps, created_at, actor_kind, actor_id)
        VALUES (%(id)s, %(merchant)s, %(number)s, %(reserve_bps)s, %(now)s,
                %(actor_kind)s, %(actor_id)s)
        """,
        {
            "id": MerchantPayoutTermsId(new_uuid7(now, rng)),
            "merchant": payee.merchant_id,
            "number": number,
            "reserve_bps": reserve_bps,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    return True


# --- where it is paid ----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class NewDestination:
    currency: Currency
    holder: str
    bank: str
    account_number: str


@dataclass(frozen=True)
class DestinationRefused:
    reason: Literal[
        "set_meanwhile", "currency_not_paid", "name_missing", "bad_account_number"
    ]


def account_number_place(destination_id: MerchantPayoutDestinationId) -> str:
    return f"merchant_payout_destination.account_number:{destination_id}"


def month_start(month: date) -> datetime:
    return datetime.combine(month, time(), UTC)


def month_after(month: date) -> date:
    return (month.replace(day=1) + timedelta(days=32)).replace(day=1)


async def schedule_run(
    conn: Connection,
    merchant_id: MerchantId,
    month: date,
    at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    due = MerchantPayoutDueV1(merchant_id=merchant_id, month=month)
    await append_fact(conn, due, actor, now, rng, deliver_at=at)


async def destination_in_force(
    conn: Connection, merchant_id: MerchantId
) -> Destination | None:
    return await fetch_one(
        conn,
        """
        SELECT id, number, currency, holder, bank, last_four, created_at
        FROM merchant_payout_destination
        WHERE merchant_id = %(merchant)s ORDER BY number DESC LIMIT 1
        """,
        {"merchant": merchant_id},
        Destination,
    )


async def set_destination(
    conn: Connection,
    payee: LockedPayee,
    number: int,
    new: NewDestination,
    secret_keys: SecretKeys,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> DestinationRefused | None:
    """`number` as in `set_payout_terms`. The merchant's first starts its monthly runs,
    on the 1st of the next month: before it, there is nowhere to pay. Each run then
    schedules the next."""
    before = await destination_in_force(conn, payee.merchant_id)
    if number != (1 if before is None else before.number + 1):
        return DestinationRefused("set_meanwhile")
    if new.currency not in await payout_currencies(conn):
        return DestinationRefused("currency_not_paid")
    holder = new.holder.strip()
    bank = new.bank.strip()
    if not holder or not bank:
        return DestinationRefused("name_missing")
    account_number = re.sub(r"[ .-]", "", new.account_number).upper()
    if _ACCOUNT_NUMBER.fullmatch(account_number) is None:
        return DestinationRefused("bad_account_number")
    destination_id = MerchantPayoutDestinationId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO merchant_payout_destination
          (id, merchant_id, number, currency, holder, bank, account_number, sealed_with,
           last_four, created_at, actor_kind, actor_id)
        VALUES (%(id)s, %(merchant)s, %(number)s, %(currency)s, %(holder)s, %(bank)s,
                %(account_number)s, %(sealed_with)s, %(last_four)s, %(now)s,
                %(actor_kind)s, %(actor_id)s)
        """,
        {
            "id": destination_id,
            "merchant": payee.merchant_id,
            "number": number,
            "currency": new.currency,
            "holder": holder,
            "bank": bank,
            "account_number": seal(
                secret_keys, account_number_place(destination_id), account_number, rng
            ),
            "sealed_with": secret_keys.current.number,
            "last_four": account_number[-4:],
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    if number == 1:
        month = month_after(now.date())
        await schedule_run(
            conn, payee.merchant_id, month, month_start(month), actor, now, rng
        )
    return None
