"""An order kept in its merchant's shop too (docs/design-in-shop.md §4).

    order_copy_asked | order_copy_cancel_wanted
        ─▶ shop_order_copy (effect, the copy's lock): what its state asks for
    order_not_sent | shipment_cancelled
        ─▶ order_copy_end (local, the order's lock)
    a copy made ─▶ order_copy_made ─▶ order_confirm_taken (`mor.orders.confirming`)

    asked ──create──▶ made | not_taken | failed
        ├─ `compensable`, sent twice ─▶ deduplicating ─find, cancel extras─▶ the same
        └─ `none`, answer lost ─find─▶ made | needs_person
    not_taken ─ the merchant has it after all ─▶ asked, taking no stock
    made ─ its order is not sent ─▶ cancelling ─▶ cancelled
    asked | not_taken | failed ─ the same ─▶ not_wanted
    needs_person ─ a person ─▶ asked | deduplicating | cancelling

Nothing we owe follows from a copy: whatever becomes of it, its order goes on. A copy
whose request is under way is not touched by a local step: the effect looks at the order
again once it has its answer.

Locks: the shop's connection, the order, the copy. Never commits."""

import random
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

import httpx2
from messaging_kit.outcome import (
    Again,
    Applied,
    ConsumerOutcome,
    Done,
    NoCall,
    RetryLater,
    Stale,
)

from mor.audit import Actor, ActorKind
from mor.checkout.sessions import read_address
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import ActorId, OrderCopyId, ShopDomain, ShopOrderId
from mor.messaging.facts import (
    OrderCopyAskedV1,
    OrderCopyCancelWantedV1,
    OrderCopyMadeV1,
)
from mor.messaging.guard import DuplicateGuard, VendorRequestState, may_send
from mor.messaging.store import append_fact
from mor.order_copies.records import (
    CopyAsk,
    CopyOperation,
    LockedCopy,
    OrderCopy,
    OrderCopyState,
)
from mor.order_copies.store import (
    ask_anew,
    copy_lines,
    find_copy,
    finish_ask,
    latest_ask,
    lock_copies,
    lock_copy,
    mark_sent,
    move_copy,
    name_shop_order,
    new_ask,
    note_too_few,
    products_sold,
    read_copy,
    record_cancelled,
    record_made,
    times_sent,
    unsend_ask,
)
from mor.orders.confirmations import read_confirmation, will_not_be_sent
from mor.orders.records import ConfirmationState
from mor.orders.store import LockedOrder, lock_order
from mor.public_ids import order_public_id
from mor.sealed import SecretKeys
from mor.shipments.records import BookingState
from mor.shipments.store import order_shipment
from mor.shops import registry
from mor.shops.apps import read_app
from mor.shops.port import (
    AccessRefused,
    CancelCopyResult,
    CopyCancelled,
    CopyRefused,
    CopyRequest,
    CreateCopyResult,
    FindCopiesResult,
    RateLimited,
    ShippingAddress,
    ShopOrder,
    ShopOrders,
    TooFewLeft,
)
from mor.shops.records import LockedConnection, ShopApp
from mor.shops.store import lock_connection, next_copy_number
from mor.shops.syncing import doubt_product
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


COPIER = Actor(ActorKind.SYSTEM, ActorId("shop_order_copy"))
ENDER = Actor(ActorKind.SYSTEM, ActorId("order_copy_end"))


@dataclass(frozen=True)
class NotSent:
    """The order never leaves. `put_back`: whether its goods are there to sell."""

    put_back: bool


async def _not_sent(conn: Connection, order: LockedOrder) -> NotSent | None:
    """For good. None: it is sent, or may still be."""
    confirmation = await read_confirmation(conn, order.id)
    if confirmation is not None and will_not_be_sent(confirmation):
        return NotSent(confirmation.state != ConfirmationState.OUT_OF_STOCK)
    shipment = await order_shipment(conn, order.id)
    if shipment is not None and shipment.booking_state == BookingState.CANCELLED:
        return NotSent(put_back=True)
    return None


# --- the effect: what to ask ---------------------------------------------------------


@dataclass(frozen=True)
class Copying:
    """Which copy, and what opens its shop's key."""

    copy_id: OrderCopyId
    secret_keys: SecretKeys


@dataclass(frozen=True, kw_only=True)
class _At:
    app: ShopApp
    shop_domain: ShopDomain
    write_key: str = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class CreateCall:
    at: _At
    ask: CopyAsk  # as it stood before this call
    guard: DuplicateGuard
    request: CopyRequest


@dataclass(frozen=True, kw_only=True)
class FindCall:
    at: _At
    reference: str


@dataclass(frozen=True, kw_only=True)
class CancelCall:
    at: _At
    ask: CopyAsk
    shop_order_id: ShopOrderId
    put_back: bool


type CopyCall = CreateCall | FindCall | CancelCall


@dataclass(frozen=True)
class CreateAnswer:
    call: CreateCall
    result: CreateCopyResult


@dataclass(frozen=True)
class FindAnswer:
    result: FindCopiesResult


@dataclass(frozen=True)
class CancelAnswer:
    call: CancelCall
    result: CancelCopyResult


type CopyAnswer = CreateAnswer | FindAnswer | CancelAnswer


async def _request(
    conn: Connection, order: LockedOrder, copy: LockedCopy
) -> CopyRequest:
    buyer = await read_address(conn, order.address_id)
    return CopyRequest(
        reference=str(copy.id),
        order_number=order_public_id(order.id),
        ships_to=ShippingAddress(
            name=buyer.name,
            line1=buyer.line1,
            line2=buyer.line2,
            city=buyer.city,
            region=buyer.region,
            postcode=buyer.postcode,
            country=buyer.country,
        ),
        lines=await copy_lines(conn, copy),
    )


async def _send_cancel(
    conn: Connection, at: _At, ask: CopyAsk, *, put_back: bool
) -> CancelCall:
    """Sent again it changes nothing, so whatever the guard."""
    assert ask.target_shop_order_id is not None  # a CHECK
    await mark_sent(conn, ask.id)
    return CancelCall(
        at=at, ask=ask, shop_order_id=ask.target_shop_order_id, put_back=put_back
    )


async def prepare_copy(
    conn: Connection, copying: Copying, now: datetime, rng: random.Random
) -> NoCall | CopyCall:
    named = await read_copy(conn, copying.copy_id)
    connection = await lock_connection(conn, copying.secret_keys, named.connection_id)
    order = await lock_order(conn, named.order_id)
    copy = await lock_copy(conn, copying.copy_id)
    not_sent = await _not_sent(conn, order)
    match copy.state:
        case (
            OrderCopyState.MADE
            | OrderCopyState.NOT_TAKEN
            | OrderCopyState.FAILED
            | OrderCopyState.NEEDS_PERSON
            | OrderCopyState.CANCELLED
            | OrderCopyState.NOT_WANTED
        ):
            return NoCall(Stale())
        case (
            OrderCopyState.ASKED
            | OrderCopyState.DEDUPLICATING
            | OrderCopyState.CANCELLING
        ):
            pass
    created = await latest_ask(conn, copy.id, CopyOperation.CREATE)
    assert created is not None, copy.id  # made with the copy
    if (
        copy.state == OrderCopyState.ASKED
        and not_sent is not None
        and created.state == VendorRequestState.NOT_SENT
    ):
        await move_copy(conn, copy, OrderCopyState.NOT_WANTED, now)
        return NoCall(Applied())
    app = await read_app(conn, copying.secret_keys, connection.app_id)
    promised = registry.order_copies(app.platform, app.copies)
    if connection.write_key is None or promised is None:
        await _lost_access(conn, copy, created.state, "no key to write with", now)
        return NoCall(Applied())
    at = _At(
        app=app, shop_domain=connection.shop_domain, write_key=connection.write_key
    )
    if copy.state == OrderCopyState.ASKED:
        if not may_send(created.state, promised.guard):
            return FindCall(at=at, reference=str(copy.id))
        await mark_sent(conn, created.id)
        return CreateCall(
            at=at,
            ask=created,
            guard=promised.guard,
            request=await _request(conn, order, copy),
        )
    cancel = await latest_ask(conn, copy.id, CopyOperation.CANCEL)
    if copy.state == OrderCopyState.CANCELLING:
        assert cancel is not None and not_sent is not None, copy.id
        return await _send_cancel(conn, at, cancel, put_back=not_sent.put_back)
    if cancel is not None and cancel.state in (
        VendorRequestState.NOT_SENT,
        VendorRequestState.SENT,
    ):
        return await _send_cancel(conn, at, cancel, put_back=True)
    return FindCall(at=at, reference=str(copy.id))


async def call_shop(
    http: httpx2.AsyncClient, environment: Environment, call: CopyCall
) -> CopyAnswer:
    at = call.at
    match call:
        case CreateCall(request=request):
            created = await registry.create_copy(
                http, environment, at.app, at.shop_domain, at.write_key, request
            )
            return CreateAnswer(call, created)
        case FindCall(reference=reference):
            found = await registry.find_copies(
                http, environment, at.app, at.shop_domain, at.write_key, reference
            )
            return FindAnswer(found)
        case CancelCall(shop_order_id=shop_order_id, put_back=put_back):
            cancelled = await registry.cancel_copy(
                http,
                environment,
                at.app,
                at.shop_domain,
                at.write_key,
                shop_order_id,
                put_back=put_back,
            )
            return CancelAnswer(call, cancelled)


# --- the effect: what came of it -----------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Step:
    """What each ending below needs, all of it locked."""

    connection: LockedConnection
    order: LockedOrder
    copy: LockedCopy
    not_sent: NotSent | None


async def complete_copy(
    conn: Connection,
    copying: Copying,
    call: CopyCall,
    answer: CopyAnswer,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater | Again:
    """The worker holds the copy's advisory lock from prepare to here, and local steps
    leave alone a copy with a request under way, so its state is the one prepare saw."""
    named = await read_copy(conn, copying.copy_id)
    connection = await lock_connection(conn, copying.secret_keys, named.connection_id)
    order = await lock_order(conn, named.order_id)
    step = _Step(
        connection=connection,
        order=order,
        copy=await lock_copy(conn, copying.copy_id),
        not_sent=await _not_sent(conn, order),
    )
    match answer:
        case CreateAnswer():
            return await _created(conn, step, answer.call, answer.result, now, rng)
        case FindAnswer():
            return await _found(conn, step, answer.result, now, rng)
        case CancelAnswer():
            return await _cancelled(conn, step, answer.call, answer.result, now, rng)


async def _made(
    conn: Connection,
    step: _Step,
    made: ShopOrder,
    now: datetime,
    rng: random.Random,
) -> Done | Again:
    number = await next_copy_number(conn, step.connection)
    copy = step.copy
    await record_made(conn, copy, made.shop_order_id, made.took_stock, number, now)
    if made.took_stock:
        for product_id in await products_sold(conn, copy):
            await doubt_product(conn, product_id, COPIER, now, rng)
    if step.not_sent is None:
        fact = OrderCopyMadeV1(order_copy_id=copy.id, order_id=copy.order_id)
        await append_fact(conn, fact, COPIER, now, rng)
        return Done(Applied())
    await _start_cancelling(conn, copy, made.shop_order_id, now, rng)
    return Again()


async def _start_cancelling(
    conn: Connection,
    copy: LockedCopy,
    shop_order_id: ShopOrderId,
    now: datetime,
    rng: random.Random,
) -> None:
    await move_copy(conn, copy, OrderCopyState.CANCELLING, now)
    await new_ask(conn, copy.id, CopyOperation.CANCEL, shop_order_id, now, rng)


async def _none_made(
    conn: Connection,
    step: _Step,
    refusal: str | None,
    now: datetime,
    rng: random.Random,
) -> Done | Again:
    """The shop has none. `refusal` None: it had too few. The merchant's word goes
    before its count: an order it confirmed gets a copy that takes nothing."""
    copy = step.copy
    if step.not_sent is not None:
        await move_copy(conn, copy, OrderCopyState.NOT_WANTED, now)
        return Done(Applied())
    if refusal is not None:
        await move_copy(conn, copy, OrderCopyState.FAILED, now, detail=refusal)
        return Done(Applied())
    await note_too_few(conn, copy)
    confirmation = await read_confirmation(conn, step.order.id)
    if (
        confirmation is not None
        and confirmation.state == ConfirmationState.CONFIRMED
        and copy.takes_stock
    ):
        await ask_anew(conn, copy, takes_stock=False, now=now, rng=rng)
        return Again()
    await move_copy(conn, copy, OrderCopyState.NOT_TAKEN, now)
    return Done(Applied())


async def _to_a_person(
    conn: Connection, copy: LockedCopy, detail: str, now: datetime
) -> Done:
    await move_copy(conn, copy, OrderCopyState.NEEDS_PERSON, now, detail=detail)
    return Done(Applied())


async def _lost_access(
    conn: Connection,
    copy: LockedCopy,
    before: VendorRequestState,
    detail: str,
    now: datetime,
) -> Done:
    """The shop does not let us write. `before`: of the request for a copy; one that got
    no answer may have made it."""
    if copy.state == OrderCopyState.ASKED and before == VendorRequestState.NOT_SENT:
        await move_copy(conn, copy, OrderCopyState.FAILED, now, detail=detail)
        return Done(Applied())
    return await _to_a_person(conn, copy, detail, now)


async def _created(
    conn: Connection,
    step: _Step,
    call: CreateCall,
    result: CreateCopyResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater | Again:
    copy, ask = step.copy, call.ask
    # A shop that may have made two is looked into before anything is decided.
    may_have_two = (
        call.guard == DuplicateGuard.COMPENSABLE and await times_sent(conn, copy.id) > 1
    )
    match result:
        case ShopOrder(shop_order_id=shop_order_id):
            await finish_ask(conn, ask.id, VendorRequestState.SUCCEEDED, now)
            if may_have_two:
                await name_shop_order(conn, copy, shop_order_id, now, detail=None)
                return Again()
            return await _made(conn, step, result, now, rng)
        case TooFewLeft() | CopyRefused():
            await finish_ask(conn, ask.id, VendorRequestState.REFUSED, now)
            refusal = result.detail if isinstance(result, CopyRefused) else None
            if may_have_two:
                await name_shop_order(conn, copy, None, now, detail=refusal)
                return Again()
            return await _none_made(conn, step, refusal, now, rng)
        case AccessRefused():
            await unsend_ask(conn, ask.id, ask.state)
            return await _lost_access(conn, copy, ask.state, "our key is refused", now)
        case RateLimited():
            await unsend_ask(conn, ask.id, ask.state)
            return RetryLater("the shop is asked too often")
        case Unavailable(detail=detail):
            await unsend_ask(conn, ask.id, ask.state)
            return RetryLater(f"unavailable: {detail}")
        case OutcomeUnknown(detail=detail):
            return RetryLater(f"outcome unknown: {detail}")
        case UndecodableBody(detail=detail):
            return await _to_a_person(conn, copy, f"its answer: {detail}", now)


async def _found(
    conn: Connection,
    step: _Step,
    result: FindCopiesResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater | Again:
    copy = step.copy
    match result:
        case ShopOrders(orders=orders):
            pass
        case AccessRefused():
            return await _to_a_person(conn, copy, "our key is refused", now)
        case RateLimited():
            return RetryLater("the shop is asked too often")
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"lookup: {detail}")
        case UndecodableBody(detail=detail):
            return await _to_a_person(conn, copy, f"its lookup: {detail}", now)
    if copy.state == OrderCopyState.ASKED:
        # Guard `none`: none found proves nothing, as the request may be on its way.
        if len(orders) != 1:
            told = f"answer lost; the shop shows {len(orders)} orders"
            return await _to_a_person(conn, copy, told, now)
        ask = await latest_ask(conn, copy.id, CopyOperation.CREATE)
        assert ask is not None, copy.id
        await finish_ask(conn, ask.id, VendorRequestState.SUCCEEDED, now)
        return await _made(conn, step, orders[0], now, rng)
    assert copy.state == OrderCopyState.DEDUPLICATING, copy
    kept: ShopOrder | None = None
    for order in orders:
        if order.shop_order_id == copy.shop_order_id:
            kept = order
    if kept is None and copy.shop_order_id is not None:
        # The merchant cancelled it there. That is its own to do, and no other of ours
        # takes its place.
        gone = f"the shop no longer has {copy.shop_order_id}"
        return await _to_a_person(conn, copy, gone, now)
    if kept is None and orders:
        kept = orders[0]
    for order in orders:
        if order != kept:
            await new_ask(
                conn, copy.id, CopyOperation.CANCEL, order.shop_order_id, now, rng
            )
            return Again()
    if kept is None:
        return await _none_made(conn, step, copy.detail, now, rng)
    return await _made(conn, step, kept, now, rng)


async def _cancelled(
    conn: Connection,
    step: _Step,
    call: CancelCall,
    result: CancelCopyResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater | Again:
    copy = step.copy
    match result:
        case CopyCancelled():
            await finish_ask(conn, call.ask.id, VendorRequestState.SUCCEEDED, now)
        case CopyRefused(detail=detail):
            await finish_ask(conn, call.ask.id, VendorRequestState.REFUSED, now)
            told = f"{call.shop_order_id} not cancelled: {detail}"
            return await _to_a_person(conn, copy, told, now)
        case AccessRefused():
            return await _to_a_person(conn, copy, "our key is refused", now)
        case RateLimited():
            return RetryLater("the shop is asked too often")
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"cancel: {detail}")
        case UndecodableBody(detail=detail):
            return await _to_a_person(conn, copy, f"its answer: {detail}", now)
    if copy.state == OrderCopyState.DEDUPLICATING:
        return Again()
    number = await next_copy_number(conn, step.connection)
    await record_cancelled(conn, copy, number, now)
    if copy.takes_stock:
        for product_id in await products_sold(conn, copy):
            await doubt_product(conn, product_id, COPIER, now, rng)
    return Done(Applied())


# --- what becomes of the order -------------------------------------------------------


async def end_copies(
    conn: Connection, order: LockedOrder, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `order_copy_end`, the order locked."""
    if await _not_sent(conn, order) is None:
        return Stale()
    moved = False
    for copy in await lock_copies(conn, order.id):
        match copy.state:
            case OrderCopyState.MADE:
                assert copy.shop_order_id is not None  # a CHECK
                await _start_cancelling(conn, copy, copy.shop_order_id, now, rng)
                wanted = OrderCopyCancelWantedV1(
                    order_copy_id=copy.id, order_id=order.id
                )
                await append_fact(conn, wanted, ENDER, now, rng)
                moved = True
            case OrderCopyState.NOT_TAKEN | OrderCopyState.FAILED:
                await move_copy(conn, copy, OrderCopyState.NOT_WANTED, now)
                moved = True
            case (
                OrderCopyState.ASKED
                | OrderCopyState.DEDUPLICATING
                | OrderCopyState.NEEDS_PERSON
                | OrderCopyState.CANCELLING
                | OrderCopyState.CANCELLED
                | OrderCopyState.NOT_WANTED
            ):
                pass
    return Applied() if moved else Stale()


async def _ask(
    conn: Connection, copy: LockedCopy, actor: Actor, now: datetime, rng: random.Random
) -> None:
    asked = OrderCopyAskedV1(order_copy_id=copy.id, order_id=copy.order_id)
    await append_fact(conn, asked, actor, now, rng)


async def record_what_was_not_taken(
    conn: Connection,
    order: LockedOrder,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The merchant has it, whatever its shop counted: the shop gets its copy, which
    takes nothing. In the transaction that confirms the order."""
    for copy in await lock_copies(conn, order.id):
        if copy.state == OrderCopyState.NOT_TAKEN:
            await ask_anew(conn, copy, takes_stock=False, now=now, rng=rng)
            await _ask(conn, copy, actor, now, rng)


# --- a person ------------------------------------------------------------------------


type Retry = Literal["look", "make"]


@dataclass(frozen=True)
class AskedAgain:
    pass


@dataclass(frozen=True)
class NothingToAsk:
    """It waits for nobody, or its order is not sent."""

    state: OrderCopyState


def ways_to_ask(copy: OrderCopy) -> tuple[Retry, ...]:
    """What a person may do about one left open, for a page to offer. None may be made
    beside one that the shop once made."""
    match copy.state:
        case OrderCopyState.FAILED:
            return ("make",)
        case OrderCopyState.NEEDS_PERSON:
            return ("look", "make") if copy.made_number is None else ("look",)
        case (
            OrderCopyState.ASKED
            | OrderCopyState.MADE
            | OrderCopyState.NOT_TAKEN
            | OrderCopyState.DEDUPLICATING
            | OrderCopyState.CANCELLING
            | OrderCopyState.CANCELLED
            | OrderCopyState.NOT_WANTED
        ):
            return ()


async def ask_again(
    conn: Connection,
    copy_id: OrderCopyId,
    how: Retry,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> AskedAgain | NothingToAsk | None:
    """`look`: what was left open is asked once more, as its guard allows. `make`: the
    person saw that the shop has none, so one is made. None: no such copy."""
    named = await find_copy(conn, copy_id)
    if named is None:
        return None
    order = await lock_order(conn, named.order_id)
    copy = await lock_copy(conn, copy_id)
    if how not in ways_to_ask(copy):
        return NothingToAsk(copy.state)
    match how:
        case "look":
            created = await latest_ask(conn, copy.id, CopyOperation.CREATE)
            assert created is not None, copy.id
            if copy.made_number is not None:
                assert copy.shop_order_id is not None  # named as it was made
                await _start_cancelling(conn, copy, copy.shop_order_id, now, rng)
            elif created.state == VendorRequestState.SENT:
                await move_copy(conn, copy, OrderCopyState.ASKED, now)
            else:
                await move_copy(
                    conn, copy, OrderCopyState.DEDUPLICATING, now, detail=copy.detail
                )
        case "make":
            if await _not_sent(conn, order) is not None:
                await move_copy(conn, copy, OrderCopyState.NOT_WANTED, now)
                return NothingToAsk(OrderCopyState.NOT_WANTED)
            confirmation = await read_confirmation(conn, order.id)
            waits = (
                confirmation is not None
                and confirmation.state == ConfirmationState.AWAITING_MERCHANT
            )
            # A merchant that confirmed it took the goods off by hand.
            takes = copy.takes_stock and waits
            await ask_anew(conn, copy, takes_stock=takes, now=now, rng=rng)
    await _ask(conn, copy, actor, now, rng)
    return AskedAgain()
