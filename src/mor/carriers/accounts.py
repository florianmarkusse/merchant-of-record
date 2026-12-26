"""Carrier accounts: one per carrier, its capabilities as data
(docs/design-shipments.md §2). Feature code reads the account's values,
never its provider. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from psycopg.rows import class_row

from mor.carriers.records import (
    CarrierAccount,
    CarrierCancelMode,
    CarrierProvider,
    CarrierTrackingMode,
    PriceExpiry,
)
from mor.db.connect import Connection
from mor.ids import CarrierAccountId, CarrierCode, new_uuid7
from mor.messaging.guard import DuplicateGuard
from mor.provider_accounts import ProviderAccountKind


@dataclass(frozen=True, kw_only=True)
class _AccountRow:
    id: CarrierAccountId
    carrier: CarrierCode
    provider: CarrierProvider
    kind: ProviderAccountKind
    base_url: str
    timeout_ms: int
    price_valid_for_s: int
    price_expiry: PriceExpiry
    book_guard: DuplicateGuard
    cancel_mode: CarrierCancelMode
    tracking_mode: CarrierTrackingMode
    poll_interval_s: int
    webhook_secret: str


def _account(row: _AccountRow) -> CarrierAccount:
    return CarrierAccount(
        id=row.id,
        carrier=row.carrier,
        provider=row.provider,
        kind=row.kind,
        base_url=row.base_url,
        timeout=timedelta(milliseconds=row.timeout_ms),
        price_valid_for=timedelta(seconds=row.price_valid_for_s),
        price_expiry=row.price_expiry,
        book_guard=row.book_guard,
        cancel_mode=row.cancel_mode,
        tracking_mode=row.tracking_mode,
        poll_interval=timedelta(seconds=row.poll_interval_s),
        webhook_secret=row.webhook_secret,
    )


async def create_carrier_account(
    conn: Connection,
    carrier: CarrierCode,
    provider: CarrierProvider,
    kind: ProviderAccountKind,
    base_url: str,
    timeout: timedelta,
    price_valid_for: timedelta,
    price_expiry: PriceExpiry,
    now: datetime,
    rng: random.Random,
    book_guard: DuplicateGuard = DuplicateGuard.VENDOR_CONSTRAINT,
    cancel_mode: CarrierCancelMode = CarrierCancelMode.API,
    tracking_mode: CarrierTrackingMode = CarrierTrackingMode.POLL,
    poll_interval: timedelta = timedelta(minutes=5),
    webhook_secret: str = "",
) -> CarrierAccountId:
    """A fake account's `base_url` names the fake's flavour, which must
    match `book_guard` (`mor.dev_vendors.carrier`)."""
    account_id = CarrierAccountId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO carrier_account
          (id, carrier, provider, kind, base_url, timeout_ms, price_valid_for_s,
           price_expiry, book_guard, cancel_mode, tracking_mode, poll_interval_s,
           webhook_secret)
        VALUES (%(id)s, %(carrier)s, %(provider)s, %(kind)s, %(base_url)s,
            %(timeout_ms)s, %(price_valid_for_s)s, %(price_expiry)s, %(book_guard)s,
            %(cancel_mode)s, %(tracking_mode)s, %(poll_interval_s)s, %(webhook_secret)s)
        """,
        {
            "id": account_id,
            "carrier": carrier,
            "provider": provider,
            "kind": kind,
            "base_url": base_url,
            "timeout_ms": int(timeout.total_seconds() * 1000),
            "price_valid_for_s": int(price_valid_for.total_seconds()),
            "price_expiry": price_expiry,
            "book_guard": book_guard,
            "cancel_mode": cancel_mode,
            "tracking_mode": tracking_mode,
            "poll_interval_s": int(poll_interval.total_seconds()),
            "webhook_secret": webhook_secret,
        },
    )
    return account_id


_ACCOUNT_COLUMNS = """
id, carrier, provider, kind, base_url, timeout_ms, price_valid_for_s,
price_expiry, book_guard, cancel_mode, tracking_mode, poll_interval_s, webhook_secret
"""


async def carrier_account(
    conn: Connection, carrier: CarrierCode
) -> CarrierAccount | None:
    async with conn.cursor(row_factory=class_row(_AccountRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_ACCOUNT_COLUMNS}
            FROM carrier_account WHERE carrier = %(carrier)s
            """,
            {"carrier": carrier},
        )
        row = await cur.fetchone()
    return None if row is None else _account(row)


async def read_carrier_account(
    conn: Connection, account_id: CarrierAccountId
) -> CarrierAccount | None:
    async with conn.cursor(row_factory=class_row(_AccountRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_ACCOUNT_COLUMNS}
            FROM carrier_account WHERE id = %(account_id)s
            """,
            {"account_id": account_id},
        )
        row = await cur.fetchone()
    return None if row is None else _account(row)
