"""Orders that wait for their merchant, for the serial and the concurrent runs of the
sync (docs/design-storefront.md §7, §10): the merchant's two answers, whoever cancels,
the end of the 2 days, selling a variant again, and the buyer's bank, which may have the
money back before anyone answered.

An order is decided once and for good. So one that was decided before a step looked,
without any lock, has to be told of as such, whatever ran at once."""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, has_row, one_row

from mor.audit import Actor, ActorKind
from mor.catalog.entering import ShopLeft, lock_entry
from mor.catalog.quantities import sell_again
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CheckoutSessionId,
    MerchantId,
    OrderId,
    PspDisputeId,
    PspPaymentId,
    ShopConnectionId,
    VariantId,
)
from mor.orders.confirmations import read_confirmation
from mor.orders.confirming import (
    Decided,
    DecidedBefore,
    NoShipmentYet,
    NoSuchOrder,
    cancel_order,
    confirm,
    say_out_of_stock,
)
from mor.orders.records import ConfirmationState
from mor.shipments.cancelling import OnItsWay
from mor.shipments.records import Cancellation, CancellationState
from tests.flow.entering_actions import MERCHANT


PSP = "http://mor/_fake/psp/acct"
BUYER = Actor(ActorKind.BUYER, ActorId("order-page"))

type Word = Literal[
    "it has it", "it is out of stock", "its buyer cancels", "it cancels"
]
WORDS: tuple[Word, ...] = (
    "it has it",
    "it is out of stock",
    "its buyer cancels",
    "it cancels",
)
ANSWERS: tuple[Word, ...] = ("it has it", "it is out of stock")
CANCELS: tuple[Word, ...] = ("its buyer cancels", "it cancels")
# How a buyer's bank ends a dispute.
type BanksWord = Literal["won", "lost"]
BANKS_WORDS: tuple[BanksWord, ...] = ("won", "lost")
CONFIRMING_MILESTONES = (
    "an order confirmed",
    "an order out of stock",
    "an order timed out",
    "a waiting order cancelled by its buyer",
    "a waiting order cancelled by its merchant",
    "a confirmed order cancelled",
    "told: confirmed before",
    "told: ended before",
    "sold again",
    "a dispute before the answer",
    "a refund a dispute held up",
    "a dispute took an unsent order's money",
)


@dataclass(frozen=True, kw_only=True)
class WaitedOrder:
    """One that waits for its merchant, or did."""

    id: OrderId
    merchant_id: MerchantId
    state: ConfirmationState
    expires_at: datetime


async def orders_that_waited(conn: Connection) -> list[WaitedOrder]:
    return await fetch_all(
        conn,
        """
        SELECT o.id, o.merchant_id, c.state, c.expires_at
        FROM order_ o JOIN order_confirmation c ON c.order_id = o.id
        ORDER BY o.id
        """,
        {},
        WaitedOrder,
    )


def still_waiting(orders: list[WaitedOrder]) -> list[WaitedOrder]:
    return [
        each for each in orders if each.state == ConfirmationState.AWAITING_MERCHANT
    ]


async def pick_order(conn: Connection, picks: random.Random) -> WaitedOrder | None:
    """Mostly one that waits still."""
    orders = await orders_that_waited(conn)
    waiting = still_waiting(orders)
    if waiting and picks.random() < 0.8:
        return picks.choice(waiting)
    return picks.choice(orders) if orders else None


@dataclass(frozen=True)
class _ShopRow:
    id: ShopConnectionId


async def shop_of(
    conn: Connection, merchant_id: MerchantId, picks: random.Random
) -> ShopConnectionId:
    """One of the merchant's, from whose admin it answers; our app may be gone there."""
    shops = await fetch_all(
        conn,
        "SELECT id FROM shop_connection WHERE merchant_id = %(merchant)s ORDER BY id",
        {"merchant": merchant_id},
        _ShopRow,
    )
    return picks.choice(shops).id


# --- the merchant's word, and whoever cancels ----------------------------------------


async def _answer(
    conn: Connection,
    connection_id: ShopConnectionId,
    order_id: OrderId,
    word: Literal["it has it", "it is out of stock"],
    now: datetime,
    rng: random.Random,
) -> str:
    async with transaction(conn):
        before = await read_confirmation(conn, order_id)
        assert before is not None, order_id
        entry = await lock_entry(conn, connection_id)
        if isinstance(entry, ShopLeft):
            return "refused: the shop left"
        match word:
            case "it has it":
                wanted, done = ConfirmationState.CONFIRMED, "an order confirmed"
                said = await confirm(conn, entry, order_id, MERCHANT, now, rng)
            case "it is out of stock":
                wanted, done = ConfirmationState.OUT_OF_STOCK, "an order out of stock"
                said = await say_out_of_stock(conn, entry, order_id, MERCHANT, now, rng)
        stands = await read_confirmation(conn, order_id)
    assert stands is not None, order_id
    match said:
        case Decided():
            assert before.state == ConfirmationState.AWAITING_MERCHANT, before
            assert stands.state == wanted, stands
            return done
        case DecidedBefore(state=state):
            assert state != ConfirmationState.AWAITING_MERCHANT, stands
            assert stands.state == state, (stands, state)
            if before.state != ConfirmationState.AWAITING_MERCHANT:
                assert before == stands, (before, stands)
            if state == ConfirmationState.CONFIRMED:
                return "told: confirmed before"
            return "told: ended before"
        case NoSuchOrder():
            raise AssertionError(f"{order_id} is its merchant's, and waited")


async def _cancel(
    conn: Connection,
    connection_id: ShopConnectionId | None,
    order_id: OrderId,
    now: datetime,
    rng: random.Random,
) -> str:
    """`connection_id`: of the merchant's admin; None on the buyer's own page."""
    async with transaction(conn):
        before = await read_confirmation(conn, order_id)
        assert before is not None, order_id
        actor = BUYER
        if connection_id is not None:
            actor = MERCHANT
            if isinstance(await lock_entry(conn, connection_id), ShopLeft):
                return "refused: the shop left"
        said = await cancel_order(conn, order_id, actor, now, rng)
        stands = await read_confirmation(conn, order_id)
    assert stands is not None, order_id
    assert stands.state != ConfirmationState.AWAITING_MERCHANT, stands
    if before.state != ConfirmationState.AWAITING_MERCHANT:
        assert before == stands, (before, stands)
    match said:
        case Cancellation(state=state):
            if stands.state == ConfirmationState.CONFIRMED:
                return "a confirmed order cancelled"
            assert state == CancellationState.CANCELLED, (said, stands)
            if stands.state != ConfirmationState.CANCELLED or before == stands:
                return "told: ended before"
            by = "buyer" if connection_id is None else "merchant"
            return f"a waiting order cancelled by its {by}"
        case NoShipmentYet():
            assert stands.state == ConfirmationState.CONFIRMED, stands
            return "not cancelled: its label is being made"
        case OnItsWay():
            raise AssertionError(f"{order_id}: no carrier scans anything here")


async def give_word(
    conn: Connection,
    connection_id: ShopConnectionId,
    order_id: OrderId,
    word: Word,
    now: datetime,
    rng: random.Random,
) -> str:
    match word:
        case "it has it" | "it is out of stock":
            return await _answer(conn, connection_id, order_id, word, now, rng)
        case "its buyer cancels":
            return await _cancel(conn, None, order_id, now, rng)
        case "it cancels":
            return await _cancel(conn, connection_id, order_id, now, rng)


# --- what is held back ---------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class HeldVariant:
    id: VariantId
    merchant_id: MerchantId


async def held_variants(conn: Connection) -> list[HeldVariant]:
    """Those its shop still has."""
    return await fetch_all(
        conn,
        """
        SELECT v.id, p.merchant_id
        FROM variant v JOIN product p ON p.id = v.product_id
        WHERE EXISTS (SELECT 1 FROM stock_hold h
                      WHERE h.variant_id = v.id AND h.released_at IS NULL)
        ORDER BY v.id, p.id
        """,
        {},
        HeldVariant,
    )


async def is_held_back(conn: Connection, variant_id: VariantId) -> bool:
    return await has_row(
        conn,
        "SELECT 1 FROM stock_hold"
        " WHERE variant_id = %(variant)s AND released_at IS NULL",
        {"variant": variant_id},
    )


async def sell_it_again(
    conn: Connection,
    connection_id: ShopConnectionId,
    variant_id: VariantId,
    now: datetime,
) -> str:
    """The merchant has it after all."""
    async with transaction(conn):
        if isinstance(await lock_entry(conn, connection_id), ShopLeft):
            return "refused: the shop left"
        await sell_again(conn, variant_id, MERCHANT, now)
        assert not await is_held_back(conn, variant_id), variant_id
    return "sold again"


# --- the PSP and the buyer's bank -----------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class PaidAt:
    """An order's payment, at the PSP."""

    payment_id: PspPaymentId
    amount_minor: int


async def payment_of(conn: Connection, order_id: OrderId) -> PaidAt:
    return await one_row(
        conn,
        """
        SELECT a.provider_payment_id AS payment_id, a.amount_minor
        FROM order_ o JOIN payment_attempt a ON a.id = o.attempt_id
        WHERE o.id = %(order)s
        """,
        {"order": order_id},
        PaidAt,
    )


@dataclass(frozen=True)
class _AtThePsp:
    id: PspPaymentId


async def pay_at_the_psp(
    conn: Connection, control: httpx2.AsyncClient, session_id: CheckoutSessionId
) -> bool:
    """The buyer finishes the session's payment. False: the PSP waits for none."""
    waiting = await fetch_all(
        conn,
        """
        SELECT p.id FROM fake_vendor.psp_fake_payment p
        WHERE p.status = 'requires_action' AND p.reference IN (
          SELECT a.id::text FROM payment_attempt a WHERE a.session_id = %(session)s)
        ORDER BY p.id
        """,
        {"session": session_id},
        _AtThePsp,
    )
    for theirs in waiting:
        answer = await control.post(
            f"{PSP}/payments/{theirs.id}/release",
            json={"outcome": "paid", "push": "once"},
        )
        assert answer.status_code == 200, answer.text
    return waiting != []


@dataclass(frozen=True)
class _OrderRow:
    id: OrderId


async def order_of(conn: Connection, session_id: CheckoutSessionId) -> OrderId | None:
    """That waited for its merchant."""
    found = await fetch_all(
        conn,
        """
        SELECT o.id FROM order_ o
        WHERE o.session_id = %(session)s
          AND EXISTS (SELECT 1 FROM order_confirmation c WHERE c.order_id = o.id)
        ORDER BY o.id
        """,
        {"session": session_id},
        _OrderRow,
    )
    return found[0].id if found else None


async def dispute_order(
    conn: Connection, control: httpx2.AsyncClient, order_id: OrderId
) -> bool:
    """The buyer's bank takes the whole payment. False: it did so before."""
    paid = await payment_of(conn, order_id)
    opened = await control.post(
        f"{PSP}/payments/{paid.payment_id}/dispute",
        json={
            "amount_minor": paid.amount_minor,
            "reason": "product_not_received",
            "debit": "with_notice",
            "stage": "dispute",
            "push": "once",
        },
    )
    assert opened.status_code in (201, 409), opened.text
    return opened.status_code == 201


@dataclass(frozen=True)
class _OpenDispute:
    id: PspDisputeId


async def disputes_open(conn: Connection) -> list[PspDisputeId]:
    found = await fetch_all(
        conn,
        """
        SELECT id FROM fake_vendor.psp_fake_dispute
        WHERE status IN ('needs_response', 'under_review') ORDER BY id
        """,
        {},
        _OpenDispute,
    )
    return [each.id for each in found]


async def bank_decides(
    control: httpx2.AsyncClient, theirs: PspDisputeId, outcome: BanksWord
) -> None:
    ended = await control.post(
        f"{PSP}/disputes/{theirs}/release", json={"outcome": outcome, "push": "once"}
    )
    # 409: it was decided at the same moment.
    assert ended.status_code in (200, 409), ended.text


async def end_every_dispute(
    conn: Connection, control: httpx2.AsyncClient, picks: random.Random
) -> None:
    for theirs in await disputes_open(conn):
        await bank_decides(control, theirs, picks.choice(BANKS_WORDS))
