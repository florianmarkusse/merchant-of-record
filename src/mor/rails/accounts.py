"""Our accounts at payout rails (docs/design-payouts.md §7), their capabilities as data.
Which one a currency is paid through is `payout_currency`'s. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from postgresql_kit.rows import fetch_one

from mor.db.connect import Connection
from mor.ids import RailAccountId, new_uuid7
from mor.messaging.guard import DuplicateGuard
from mor.provider_accounts import ProviderAccountKind
from mor.rails.port import RailAccount, RailProvider, RailStatusMode


@dataclass(frozen=True, kw_only=True)
class _AccountRow:
    id: RailAccountId
    name: str
    provider: RailProvider
    kind: ProviderAccountKind
    base_url: str
    timeout_ms: int
    status_mode: RailStatusMode
    transfer_guard: DuplicateGuard
    poll_interval_s: int
    webhook_secret: str


def _account(row: _AccountRow) -> RailAccount:
    return RailAccount(
        id=row.id,
        name=row.name,
        provider=row.provider,
        kind=row.kind,
        base_url=row.base_url,
        timeout=timedelta(milliseconds=row.timeout_ms),
        status_mode=row.status_mode,
        transfer_guard=row.transfer_guard,
        poll_interval=timedelta(seconds=row.poll_interval_s),
        webhook_secret=row.webhook_secret,
    )


async def create_rail_account(
    conn: Connection,
    name: str,
    provider: RailProvider,
    kind: ProviderAccountKind,
    base_url: str,
    timeout: timedelta,
    status_mode: RailStatusMode,
    transfer_guard: DuplicateGuard,
    webhook_secret: str,
    now: datetime,
    rng: random.Random,
    poll_interval: timedelta = timedelta(minutes=10),
) -> RailAccount:
    account = RailAccount(
        id=RailAccountId(new_uuid7(now, rng)),
        name=name,
        provider=provider,
        kind=kind,
        base_url=base_url,
        timeout=timeout,
        status_mode=status_mode,
        transfer_guard=transfer_guard,
        poll_interval=poll_interval,
        webhook_secret=webhook_secret,
    )
    await conn.execute(
        """
        INSERT INTO rail_account
          (id, name, provider, kind, base_url, timeout_ms, status_mode, transfer_guard,
           poll_interval_s, webhook_secret, created_at)
        VALUES (%(id)s, %(name)s, %(provider)s, %(kind)s, %(base_url)s, %(timeout_ms)s,
                %(status_mode)s, %(transfer_guard)s, %(poll_interval_s)s,
                %(webhook_secret)s, %(now)s)
        """,
        {
            "id": account.id,
            "name": name,
            "provider": provider,
            "kind": kind,
            "base_url": base_url,
            "timeout_ms": int(timeout.total_seconds() * 1000),
            "status_mode": status_mode,
            "transfer_guard": transfer_guard,
            "poll_interval_s": int(poll_interval.total_seconds()),
            "webhook_secret": webhook_secret,
            "now": now,
        },
    )
    return account


_COLUMNS = """
id, name, provider, kind, base_url, timeout_ms, status_mode, transfer_guard,
poll_interval_s, webhook_secret
"""


async def read_rail_account(
    conn: Connection, account_id: RailAccountId
) -> RailAccount | None:
    row = await fetch_one(
        conn,
        f"SELECT {_COLUMNS} FROM rail_account WHERE id = %(account)s",
        {"account": account_id},
        _AccountRow,
    )
    return None if row is None else _account(row)


async def rail_account_by_name(conn: Connection, name: str) -> RailAccount | None:
    row = await fetch_one(
        conn,
        f"SELECT {_COLUMNS} FROM rail_account WHERE name = %(name)s",
        {"name": name},
        _AccountRow,
    )
    return None if row is None else _account(row)
