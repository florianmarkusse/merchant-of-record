"""Shared steps of the refund tests: a paid order, asking for its money back, and what
the PSP and our tables say of it."""

import uuid
from dataclasses import dataclass

from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.db.connect import connect
from mor.ids import OrderId, PspRefundId, RefundId
from mor.money.currency import Currency
from mor.orders.store import lock_order
from mor.refunds.records import OrderRefundReason, RefundReason, RefundState
from mor.refunds.requests import (
    DisputeOpen,
    NotRefundable,
    NotStuck,
    RefundMade,
    RefundUnits,
    TriedAgain,
    TriedSince,
    request_refund,
    try_again,
)
from tests.helpers import count_rows
from tests.payments.support import ACTOR, Setup, approve_at_the_psp, drain


async def paid_order(setup: Setup) -> OrderId:
    await approve_at_the_psp(setup)
    await drain(setup)
    return await only_order(setup)


async def only_order(setup: Setup) -> OrderId:
    async with await connect(setup.url) as conn:
        return OrderId(
            await one_value(conn, "SELECT id FROM order_ ORDER BY id", {}, uuid.UUID)
        )


async def ask(
    setup: Setup,
    order_id: OrderId,
    quantity: int,
    reason: OrderRefundReason = RefundReason.WITHDRAWAL,
    line: int = 0,
) -> RefundMade | NotRefundable:
    async with await connect(setup.url) as conn, transaction(conn):
        order = await lock_order(conn, order_id)
        assert order is not None
        return await request_refund(
            conn,
            order,
            reason,
            [RefundUnits(line, quantity)],
            ACTOR,
            setup.clock[0],
            setup.rng,
        )


async def made_refund(
    setup: Setup,
    order_id: OrderId,
    quantity: int,
    reason: OrderRefundReason = RefundReason.WITHDRAWAL,
) -> RefundMade:
    made = await ask(setup, order_id, quantity, reason)
    assert isinstance(made, RefundMade), made
    return made


async def again(
    setup: Setup, refund_id: RefundId, seen: int = 1
) -> TriedAgain | NotStuck | TriedSince | DisputeOpen:
    """By a person who saw `seen` tries."""
    async with await connect(setup.url) as conn, transaction(conn):
        return await try_again(conn, refund_id, seen, ACTOR, setup.clock[0], setup.rng)


@dataclass(frozen=True, kw_only=True)
class Try:
    state: RefundState
    outcome: RefundState
    provider_refund_id: PspRefundId | None
    sends: int


async def tries_seen(setup: Setup) -> list[Try]:
    """Of every refund, oldest first, each with its refund's state."""
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT r.state, t.outcome, t.provider_refund_id, t.sends
            FROM refund_request t JOIN refund r ON r.id = t.refund_id
            ORDER BY r.requested_at, r.id, t.number
            """,
            {},
            Try,
        )


async def balance_of(setup: Setup, kind: str, currency: Currency = Currency.SGD) -> int:
    async with await connect(setup.url) as conn:
        return await one_value(
            conn,
            """
            SELECT coalesce(sum(amount_minor), 0)::bigint FROM journal_line
            WHERE account_kind::text = %(kind)s AND currency = %(currency)s
            """,
            {"kind": kind, "currency": currency},
            int,
        )


async def refunds_at_the_psp(setup: Setup) -> int:
    return await count_rows(
        setup.url, "SELECT count(*) FROM fake_vendor.psp_fake_refund"
    )


async def end_at_the_psp(setup: Setup, tried: Try, outcome: str) -> None:
    """The PSP ends the try's refund, or its money comes back."""
    told = await setup.wired.control.post(
        f"{setup.shop.account.base_url}/refunds/{tried.provider_refund_id}/release",
        json={"outcome": outcome},
    )
    assert told.status_code == 200, told.text


async def script_refund_fault(setup: Setup, fault: str) -> None:
    scripted = await setup.wired.control.post(
        "http://mor/_fake/psp/faults",
        json={
            "account": setup.shop.account.name,
            "operation": "refund",
            "fault": fault,
        },
    )
    assert scripted.status_code == 204, scripted.text
