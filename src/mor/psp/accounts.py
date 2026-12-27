"""PSP accounts and the routing rows that pick one for a payment
(docs/design-payments.md §3). Feature code never names a provider: which
account takes a payment is data."""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from psycopg.rows import class_row

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import CountryCode, MerchantId, PspAccountId, PspRouteId, new_uuid7
from mor.messaging.guard import DuplicateGuard
from mor.provider_accounts import ProviderAccountKind
from mor.psp.port import (
    CaptureMode,
    PaymentMethod,
    PspAccount,
    PspProvider,
    SettlementMode,
    StatusMode,
)


# One new route at a time: a second waits, then takes the next number.
ROUTE_LOCK = "psp:routes"


@dataclass(frozen=True, kw_only=True)
class _AccountRow:
    id: PspAccountId
    name: str
    provider: PspProvider
    kind: ProviderAccountKind
    base_url: str
    timeout_ms: int
    status_mode: StatusMode
    capture_mode: CaptureMode
    create_guard: DuplicateGuard
    capture_guard: DuplicateGuard
    refund_guard: DuplicateGuard
    evidence_guard: DuplicateGuard
    methods: list[PaymentMethod]
    poll_interval_s: int
    webhook_secret: str
    settlement_mode: SettlementMode
    settlement_interval_s: int
    partial_refunds: bool


def _account(row: _AccountRow) -> PspAccount:
    return PspAccount(
        id=row.id,
        name=row.name,
        provider=row.provider,
        kind=row.kind,
        base_url=row.base_url,
        timeout=timedelta(milliseconds=row.timeout_ms),
        status_mode=row.status_mode,
        capture_mode=row.capture_mode,
        create_guard=row.create_guard,
        capture_guard=row.capture_guard,
        refund_guard=row.refund_guard,
        evidence_guard=row.evidence_guard,
        methods=tuple(row.methods),
        poll_interval=timedelta(seconds=row.poll_interval_s),
        webhook_secret=row.webhook_secret,
        settlement_mode=row.settlement_mode,
        settlement_interval=timedelta(seconds=row.settlement_interval_s),
        partial_refunds=row.partial_refunds,
    )


async def create_psp_account(
    conn: Connection,
    name: str,
    provider: PspProvider,
    kind: ProviderAccountKind,
    base_url: str,
    timeout: timedelta,
    status_mode: StatusMode,
    capture_mode: CaptureMode,
    guard: DuplicateGuard,
    methods: tuple[PaymentMethod, ...],
    webhook_secret: str,
    settlement_mode: SettlementMode,
    now: datetime,
    rng: random.Random,
    poll_interval: timedelta = timedelta(seconds=30),
    settlement_interval: timedelta = timedelta(hours=1),
    partial_refunds: bool = True,
) -> PspAccount:
    """One guard for creating, capturing, refunding and answering a dispute: the
    fake keeps keys for all or for none. A real PSP's row can set them apart. Its
    settlement is read once `mor.settlement.fetch.start_settlement_reading`
    starts it, and a polled one's disputes are listed once
    `mor.disputes.polling.start_dispute_listing` does, as in the seed. Never
    commits."""
    account_id = PspAccountId(new_uuid7(now, rng))
    method_values: list[str] = []
    for method in methods:
        method_values.append(method.value)
    await conn.execute(
        """
        INSERT INTO psp_account
          (id, name, provider, kind, base_url, timeout_ms, status_mode,
           capture_mode, create_guard, capture_guard, refund_guard,
           evidence_guard, methods, poll_interval_s, webhook_secret, settlement_mode,
           settlement_interval_s, partial_refunds, created_at)
        VALUES (%(id)s, %(name)s, %(provider)s, %(kind)s, %(base_url)s, %(timeout_ms)s,
            %(status_mode)s, %(capture_mode)s, %(create_guard)s, %(capture_guard)s,
            %(refund_guard)s, %(evidence_guard)s,
            %(methods)s::payment_method[], %(poll_interval_s)s, %(webhook_secret)s,
            %(settlement_mode)s, %(settlement_interval_s)s, %(partial_refunds)s,
            %(created_at)s)
        """,
        {
            "id": account_id,
            "name": name,
            "provider": provider.value,
            "kind": kind.value,
            "base_url": base_url,
            "timeout_ms": int(timeout.total_seconds() * 1000),
            "status_mode": status_mode.value,
            "capture_mode": capture_mode.value,
            "create_guard": guard.value,
            "capture_guard": guard.value,
            "refund_guard": guard.value,
            "evidence_guard": guard.value,
            "methods": method_values,
            "poll_interval_s": int(poll_interval.total_seconds()),
            "webhook_secret": webhook_secret,
            "settlement_mode": settlement_mode.value,
            "settlement_interval_s": int(settlement_interval.total_seconds()),
            "partial_refunds": partial_refunds,
            "created_at": now,
        },
    )
    return PspAccount(
        id=account_id,
        name=name,
        provider=provider,
        kind=kind,
        base_url=base_url,
        timeout=timeout,
        status_mode=status_mode,
        capture_mode=capture_mode,
        create_guard=guard,
        capture_guard=guard,
        refund_guard=guard,
        evidence_guard=guard,
        methods=methods,
        poll_interval=poll_interval,
        webhook_secret=webhook_secret,
        settlement_mode=settlement_mode,
        settlement_interval=settlement_interval,
        partial_refunds=partial_refunds,
    )


_ACCOUNT_COLUMNS = """
id, name, provider, kind, base_url, timeout_ms, status_mode, capture_mode,
create_guard, capture_guard, refund_guard, evidence_guard, methods, poll_interval_s,
webhook_secret, settlement_mode, settlement_interval_s, partial_refunds
"""


async def read_psp_account(
    conn: Connection, account_id: PspAccountId
) -> PspAccount | None:
    async with conn.cursor(row_factory=class_row(_AccountRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_ACCOUNT_COLUMNS}
            FROM psp_account WHERE id = %(account_id)s
            """,
            {"account_id": account_id},
        )
        row = await cur.fetchone()
    return None if row is None else _account(row)


async def psp_account_by_name(conn: Connection, name: str) -> PspAccount | None:
    async with conn.cursor(row_factory=class_row(_AccountRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_ACCOUNT_COLUMNS}
            FROM psp_account WHERE name = %(name)s
            """,
            {"name": name},
        )
        row = await cur.fetchone()
    return None if row is None else _account(row)


async def add_route(
    conn: Connection,
    account_id: PspAccountId,
    merchant_id: MerchantId | None,
    buyer_country: CountryCode | None,
    effective_from: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> PspRouteId:
    """A new routing row; rows are never changed. The next number is taken
    under a transaction-level lock. Never commits."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%(lock)s, 0))",
        {"lock": ROUTE_LOCK},
    )
    route_id = PspRouteId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO psp_route
          (id, number, merchant_id, buyer_country, psp_account_id,
           effective_from, created_at, actor_kind, actor_id)
        VALUES
          (%(id)s, (SELECT coalesce(max(number), 0) + 1 FROM psp_route),
           %(merchant)s, %(country)s, %(account)s, %(effective_from)s, %(now)s,
           %(actor_kind)s, %(actor_id)s)
        """,
        {
            "id": route_id,
            "merchant": merchant_id,
            "country": buyer_country,
            "account": account_id,
            "effective_from": effective_from,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    return route_id


@dataclass(frozen=True)
class Routed:
    route_id: PspRouteId
    account: PspAccount


async def route_for(
    conn: Connection, merchant_id: MerchantId, buyer_country: CountryCode, now: datetime
) -> Routed | None:
    """The account for a payment: among rows in force that match, the most
    specific (merchant and country, merchant, country, neither), then the
    newest."""
    async with conn.cursor(row_factory=class_row(_RouteRow)) as cur:
        await cur.execute(
            """
        SELECT id, psp_account_id FROM psp_route
        WHERE effective_from <= %(now)s
          AND (merchant_id IS NULL OR merchant_id = %(merchant)s)
          AND (buyer_country IS NULL OR buyer_country = %(country)s)
        ORDER BY (merchant_id IS NOT NULL) DESC, (buyer_country IS NOT NULL) DESC,
                 effective_from DESC, number DESC
        LIMIT 1
        """,
            {"now": now, "merchant": merchant_id, "country": buyer_country},
        )
        route = await cur.fetchone()
    if route is None:
        return None
    account = await read_psp_account(conn, route.psp_account_id)
    assert account is not None
    return Routed(route.id, account)


@dataclass(frozen=True)
class _RouteRow:
    id: PspRouteId
    psp_account_id: PspAccountId
