"""Orders that wait for their merchant under real concurrency
(docs/design-storefront.md §7, §10; docs/design-architecture.md §10, layer 3): what the
serial catalog-flow cannot show, such as an answer that a cancel crosses, or a payment
that takes what is just being held back. A run of its own, as in shop-runs hardly any
order is decided by two at once.

A run starts with one live shop that has a few of one variant, by stock, or of two that
share one count, and two or
three buyers' paid orders of it. A checkout for what is left is quoted. Something of
every order is due as the tasks start: the end of its 2 days, the fact that makes its
label, its bank's dispute, that dispute's end after it was refused, its copy, which
may go wrong or find too few in the shop, the fact that its shop took the goods, which
confirms it where its merchant chose so, or nothing. In one start the shop counts too
few for the copies of orders whose labels are booked as it takes the goods. Up to eight
workers, a monitor, the driver and two people start on that at once.

The people come for the same order first: the merchant has it or not, or it or the buyer
cancels, some turns later once more; they sell a held variant again, and buy what is
left. The driver is the shop, whose stock changes, or whose product alone does, or which
counts its variants apart or together from then on, the
buyers' banks, the clock, a step that crashes, a call for a copy of an order that goes
wrong or whose worker dies, and a fact met twice. The shop gets copies of the orders in
most runs, of one of the kinds of `COPY_KINDS` (docs/design-in-shop.md §4).

The monitor checks the rules of confirming_checks.py, taking_checks.py and
copy_checks.py, and that no
refund exceeds its payment, one snapshot at a time. Drained, every dispute ended and
every 2 days over, each order has its shipment or its buyer the money, once, and its
shop has each that is sent and no other."""

import random
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Literal

from fuzz_check import parallel_run, postgresql_scheduler
from postgresql_kit.connection import transaction

from mor.db.connect import Connection, connect
from mor.ids import (
    CheckoutSessionId,
    HsCode,
    MerchantId,
    MerchantSku,
    OrderId,
    VariantId,
)
from mor.messaging.routing import ConsumerName
from mor.order_copies.records import Keeping
from mor.orders.confirmations import TIME_TO_CONFIRM
from mor.shops.records import CopyStock
from tests.budget import Profile, examples
from tests.concurrent.actions import (
    a_due_fact_is_met_twice,
    a_fact_is_met_again,
    a_local_step_crashes,
    run_all_but,
)
from tests.concurrent.run import (
    Run,
    assert_replays,
    drain,
    idle,
    move_clock,
    open_ours,
    run_concurrently,
    run_reached,
    started,
    stream,
    until_people_left,
    until_quiet,
)
from tests.flow import reach
from tests.flow.catalog_actions import classify, known_products, shown_now
from tests.flow.confirming_actions import (
    ANSWERS,
    BANKS_WORDS,
    CANCELS,
    CONFIRMING_MILESTONES,
    WORDS,
    bank_decides,
    dispute_order,
    disputes_open,
    end_every_dispute,
    give_word,
    held_variants,
    order_of,
    orders_that_waited,
    pay_at_the_psp,
    pick_order,
    sell_it_again,
    shop_of,
    still_waiting,
)
from tests.flow.confirming_checks import (
    check_confirmations,
    check_confirmations_ended,
    confirmations_reached,
    nothing_seen,
)
from tests.flow.connecting_checks import connections, unhandled_but_renewals
from tests.flow.copy_actions import (
    COPY_KINDS,
    a_keeping,
    a_person_ends_what_is_left,
)
from tests.flow.copy_checks import (
    COPY_MILESTONES,
    check_copies,
    check_copies_ended,
    copies_reached,
)
from tests.flow.forgetting_checks import enter
from tests.flow.refund_checks import check_refunds_stay_within_the_capture
from tests.flow.storefront_actions import (
    a_way,
    cart_of_one,
    check_out,
    move_storefront,
    open_for_business,
    pay_for,
    quoted_sessions,
    variants_of,
)
from tests.flow.taking_checks import (
    check_none_left_open,
    check_takings,
    check_what_is_left,
)
from tests.helpers import TEST_URL, shop_faults_off
from tests.run_clock import RUN_START, check_moments
from tests.shops.catalog import Goods, goods, put, set_stock, sharing, with_stock
from tests.shops.copies import keep_copies
from tests.shops.support import (
    EMBEDDED_FLAVOURS,
    SHOP,
    Shops,
    fault,
    install,
    link,
    new_merchant,
    open_app,
    register_app,
)


SHIRT = goods("p-1", MerchantSku("LIN-S"))
SHIRTS = goods("p-1", MerchantSku("LIN-S"), MerchantSku("LIN-M"))
SHIRT_S = SHIRT.sizes[0].platform_variant_id
CODE = HsCode("620449")
LEAST_ACTIONS = 2
MOST_ACTIONS = 6
LEAST_VISITS = 1
MOST_VISITS = 4
READING_TURNS = (0, 1, 1, 8, 30)
STEPS = (
    ConsumerName.ORDER_CONFIRMATION_EXPIRE,
    ConsumerName.SHIPMENT_CREATE,
    ConsumerName.SHIPMENT_CANCEL_REFUND,
    ConsumerName.DISPUTE_EVENT_APPLY,
    ConsumerName.DISPUTE_REFUNDS_RESUME,
    ConsumerName.ORDER_COPY_END,
    ConsumerName.ORDER_CONFIRM_TAKEN,
)
# What of the first orders is due at the start; None: nothing. "too few there": their
# copies, which the shop counts too few for, of a merchant who wants its labels as the
# shop takes the goods.
type _Due = ConsumerName | Literal["too few there"] | None
DUE: tuple[_Due, ...] = (
    ConsumerName.ORDER_CONFIRMATION_EXPIRE,
    ConsumerName.ORDER_CONFIRMATION_EXPIRE,
    ConsumerName.SHIPMENT_CREATE,
    ConsumerName.DISPUTE_EVENT_APPLY,
    ConsumerName.DISPUTE_REFUNDS_RESUME,
    ConsumerName.SHOP_ORDER_COPY,
    ConsumerName.SHOP_ORDER_COPY,
    ConsumerName.SHOP_ORDER_COPY,
    ConsumerName.ORDER_CONFIRM_TAKEN,
    ConsumerName.ORDER_CONFIRM_TAKEN,
    None,
    "too few there",
)
TAKING_KINDS = tuple(
    kind
    for kind in COPY_KINDS
    if kind is not None and kind.stock == CopyStock.TAKES_STOCK
)
# The driver's.
ACTIONS = (
    "its stock changes",
    "its product changes",
    "its stock is counted otherwise",
    "a bank moves",
    "a bank moves",
    "an order's time is up",
    "a step crashes",
    "a call for a copy goes wrong",
    "a call for a copy goes wrong",
    "a worker dies at its call",
    "a fact met again",
    "a label's fact met twice",
)
# A person's.
VISITS = (
    "decides an order",
    "decides an order",
    "decides an order",
    "sells it again",
    "buys what is left",
    "buys what is left",
)
# Too rare here, where one shop's few orders are mostly cancelled: catalog-flow walks to
# them.
LEFT_TO_THE_SERIAL = (
    "a copy waited for a person",
    "a copy that takes no stock after all",
)
MILESTONES = (
    *CONFIRMING_MILESTONES,
    *(each for each in COPY_MILESTONES if each not in LEFT_TO_THE_SERIAL),
    "a worker died at its call",
    "a checkout can be paid",
    "no payment: sold out",
    "a task paused at a lock",
)


@dataclass(kw_only=True)
class _World:
    """One run: what its tasks share."""

    run: Run
    shops: Shops
    rng: random.Random  # the driver's picks
    shirt: Goods  # how the shop counts it
    orders: list[OrderId]  # of the start
    left: CheckoutSessionId | None  # a checkout for what is left
    due: _Due  # at the start
    met: set[str]


# --- the driver: the shop, the banks and the clock -----------------------------------


async def _act(state: _World, action: str) -> None:
    rng = state.rng
    match action:
        case "its stock changes":
            await set_stock(state.shops, SHIRT_S, rng.randint(0, 4))
        case "its product changes":
            renamed = replace(state.shirt, title=f"Linen shirt {rng.randrange(1000)}")
            await put(state.shops, with_stock(renamed, rng.randint(1, 3)))
        case "its stock is counted otherwise":
            if len(state.shirt.sizes) > 1:
                together = state.shirt.sizes[0].pool is not None
                state.shirt = SHIRTS if together else sharing(SHIRTS, 1)
            await put(state.shops, with_stock(state.shirt, rng.randint(1, 3)))
        case "a bank moves":
            async with await open_ours(state.run) as conn:
                theirs = await disputes_open(conn)
                order = await pick_order(conn, rng)
            control = state.shops.wired.control
            if theirs:
                await bank_decides(control, rng.choice(theirs), rng.choice(BANKS_WORDS))
            elif order is not None:
                async with await open_ours(state.run) as conn:
                    await dispute_order(conn, control, order.id)
        case "an order's time is up":
            async with await open_ours(state.run) as conn:
                waiting = still_waiting(await orders_that_waited(conn))
            if waiting:
                left = waiting[0].expires_at - state.run.clock[0]
                move_clock(state.run, max(left, timedelta(0)))
        case "a step crashes":
            await a_local_step_crashes(state.run, rng, STEPS)
        case "a call for a copy goes wrong":
            kinds = ("fail_500", "timeout_after_work", "timeout_after_work")
            await fault(state.shops, "orders", rng.choice(kinds))
        case "a worker dies at its call":
            state.shops.wired.network.crash_next = rng.choice(
                ("before_send", "after_answer")
            )
        case "a fact met again":
            await a_fact_is_met_again(state.run, rng, STEPS)
        case "a label's fact met twice":
            await a_due_fact_is_met_twice(state.run, rng, ConsumerName.SHIPMENT_CREATE)
        case _:
            raise AssertionError(f"unknown action {action!r}")


async def _drive(state: _World, actions: Sequence[str]) -> None:
    for action in actions:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {action}")
        await _act(state, action)
    await until_people_left(state.run)
    await until_quiet(state.run)
    async with await open_ours(state.run) as conn:
        await end_every_dispute(conn, state.shops.wired.control, state.rng)
    await until_quiet(state.run)
    move_clock(state.run, TIME_TO_CONFIRM)
    await until_quiet(state.run)
    await drain(state.run, 14)
    async with await open_ours(state.run) as conn:
        async with transaction(conn):
            await shop_faults_off(conn)
        state.shops.wired.network.crash_next = None
        for _ in range(3):  # what they ask again may wait for them once more
            ids = stream(state.run)
            if await a_person_ends_what_is_left(conn, state.run.clock[0], ids) == 0:
                break
            state.met.add("a copy waited for a person")
            await until_quiet(state.run)
            await drain(state.run, 14)


# --- the people ----------------------------------------------------------------------


async def _look_on(state: _World, rng: random.Random) -> None:
    for _ in range(rng.choice(READING_TURNS)):
        await postgresql_scheduler.gate(state.run.schedule, "turn: reads the page")


async def _decides(state: _World, rng: random.Random, order_id: OrderId) -> None:
    """What a merchant said it may take back some turns later."""
    async with await open_ours(state.run) as conn:
        shop = (await connections(conn))[0].id
        now, ids = state.run.clock[0], stream(state.run)
        ended = await give_word(conn, shop, order_id, rng.choice(WORDS), now, ids)
        state.met.add(ended)
        if rng.randrange(3) == 0:
            return
        await _look_on(state, rng)
        now = state.run.clock[0]
        if ended == "an order out of stock":
            await _sells_it_again(state, rng)
        elif ended == "an order confirmed":
            word = rng.choice((*CANCELS, *CANCELS, *ANSWERS))
            state.met.add(await give_word(conn, shop, order_id, word, now, ids))


async def _decides_any(state: _World, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        order = await pick_order(conn, rng)
    if order is not None:
        await _look_on(state, rng)
        await _decides(state, rng, order.id)


async def _sells_it_again(state: _World, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        for held in await held_variants(conn):
            shop = await shop_of(conn, held.merchant_id, rng)
            now = state.run.clock[0]
            state.met.add(await sell_it_again(conn, shop, held.id, now))


async def _buys(state: _World, rng: random.Random) -> None:
    """What is left, with the checkout that is there or one of its own."""
    async with await open_ours(state.run) as conn:
        now, ids = state.run.clock[0], stream(state.run)
        session_id, state.left = state.left, None
        if session_id is None:
            seller = (await connections(conn))[0].merchant_id
            variant_id = await _a_variant(conn, rng)
            session_id = await _checked_out(state, conn, seller, variant_id)
        if session_id is None:
            return
        await _look_on(state, rng)
        now = state.run.clock[0]
        paid = await pay_for(conn, session_id, now, ids, alone=False)
        state.met.add(paid)
        if paid == "a checkout can be paid" and rng.randrange(2) == 0:
            for _ in range(rng.choice(READING_TURNS)):
                await idle(state.run)
            await pay_at_the_psp(conn, state.shops.wired.control, session_id)


async def _visit(state: _World, rng: random.Random) -> None:
    visits = rng.choices(VISITS, k=rng.randint(LEAST_VISITS, MOST_VISITS))
    await postgresql_scheduler.gate(state.run.schedule, "turn: the same order")
    if rng.randrange(5) == 0:
        await _buys(state, rng)  # beside the other's word on it
    else:
        await _decides(state, rng, state.orders[0])
    for visit in visits:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {visit}")
        match visit:
            case "decides an order":
                await _decides_any(state, rng)
            case "sells it again":
                await _sells_it_again(state, rng)
            case "buys what is left":
                await _buys(state, rng)
            case _:
                raise AssertionError(f"unknown visit {visit!r}")


# --- the run -------------------------------------------------------------------------


async def _a_variant(conn: Connection, rng: random.Random) -> VariantId:
    """Of the shop's one product, which never loses one."""
    (product_id,) = await known_products(conn)
    return rng.choice(await variants_of(conn, product_id))


async def _checked_out(
    state: _World, conn: Connection, merchant_id: MerchantId, variant_id: VariantId
) -> CheckoutSessionId | None:
    """A buyer's checkout of one of it. None: there is none left."""
    now, ids = state.run.clock[0], stream(state.run)
    before = set(await quoted_sessions(conn))
    cart_id = await cart_of_one(conn, merchant_id, variant_id, now, ids)
    await check_out(conn, cart_id, now, ids, way=a_way(state.rng), alone=False)
    for session_id in await quoted_sessions(conn):
        if session_id not in before:
            return session_id
    return None


async def _start(state: _World) -> None:
    """Before the tasks start; see the module's docstring."""
    rng, shops, run = state.rng, state.shops, state.run
    http, control = shops.wired.http, shops.wired.control
    merchant_id = await new_merchant(shops)
    await link(shops, merchant_id, SHOP)
    await install(shops)
    orders = rng.choice((2, 2, 3))
    state.shirt = rng.choice((SHIRT, sharing(SHIRTS, 1), sharing(SHIRTS, 1)))
    await put(shops, with_stock(state.shirt, orders + 1))
    opened = await open_app(shops)
    assert opened.status_code == 200, opened.text
    few = state.due == "too few there"
    due = ConsumerName.SHOP_ORDER_COPY if state.due == "too few there" else state.due
    if shops.app.copies is not None:
        keeping = a_keeping(shops.app.copies, rng)
        # Too few in the shop, which leaves it to the merchant, needs a copy still due.
        at_once = due == ConsumerName.ORDER_CONFIRM_TAKEN or (
            due == ConsumerName.SHOP_ORDER_COPY and rng.random() < 0.75
        )
        if few or (at_once and shops.app.copies.stock == CopyStock.TAKES_STOCK):
            keeping = Keeping.ONCE_TAKEN
        await keep_copies(shops, keeping=keeping)
    withheld = () if due is None else (due,)
    async with await open_ours(run) as conn:
        await run_all_but(run, conn, http, ())
        now, ids = run.clock[0], stream(run)
        await enter(conn, merchant_id, now, ids)
        await open_for_business(conn, control, [merchant_id], now, ids)
        for product_id in await known_products(conn):
            shown = await shown_now(conn, product_id)
            assert shown is not None, product_id
            await classify(conn, product_id, CODE, shown, now, ids)
        shop = (await connections(conn))[0].id
        await move_storefront(conn, shop, "go live", now)
        for _ in range(orders):
            variant_id = await _a_variant(conn, rng)
            session_id = await _checked_out(state, conn, merchant_id, variant_id)
            assert session_id is not None, "there is enough"
            paid = await pay_for(conn, session_id, now, ids)
            assert paid == "a checkout can be paid", paid
            await run_all_but(run, conn, http, withheld)
            assert await pay_at_the_psp(conn, control, session_id), session_id
            await run_all_but(run, conn, http, withheld)
            order_id = await order_of(conn, session_id)
            assert order_id is not None, session_id
            state.orders.append(order_id)
        if due in (
            ConsumerName.DISPUTE_EVENT_APPLY,
            ConsumerName.DISPUTE_REFUNDS_RESUME,
        ):
            for order_id in state.orders:
                await dispute_order(conn, control, order_id)
            await run_all_but(run, conn, http, withheld)
        if due == ConsumerName.DISPUTE_REFUNDS_RESUME:
            # All but the first, which is decided as its dispute ends.
            for order_id in state.orders[1:]:
                word = rng.choice(("it is out of stock", "it cancels"))
                state.met.add(await give_word(conn, shop, order_id, word, now, ids))
            for theirs in await disputes_open(conn):
                await bank_decides(control, theirs, rng.choice(("won", "won", "lost")))
            await run_all_but(run, conn, http, withheld)
        if due == ConsumerName.ORDER_CONFIRMATION_EXPIRE:
            move_clock(run, TIME_TO_CONFIRM)
            await run_all_but(run, conn, http, withheld)
        if few:  # sold a moment ago, and we have not heard
            await set_stock(state.shops, SHIRT_S, 0, "held")
        elif due == ConsumerName.SHOP_ORDER_COPY:
            await _on_their_way(state)
        variant_id = await _a_variant(conn, rng)
        state.left = await _checked_out(state, conn, merchant_id, variant_id)


async def _on_their_way(state: _World) -> None:
    """What the first copies meet, as somebody decides their orders."""
    for _ in range(2):
        match state.rng.choice(("nothing", "too few", "too few", "fails", "is lost")):
            case "nothing":
                pass
            case "too few":  # sold a moment ago, and we have not heard
                await set_stock(state.shops, SHIRT_S, 0, "held")
            case "fails":
                await fault(state.shops, "orders", "fail_500")
            case "is lost":
                await fault(state.shops, "orders", "timeout_after_work")
            case _:
                raise AssertionError("unknown")


async def _check_drained(state: _World) -> None:
    async with await connect(TEST_URL) as conn:
        assert await unhandled_but_renewals(conn) == 0
        await check_takings(conn)
        await check_none_left_open(conn, state.run.clock[0])
        await check_refunds_stay_within_the_capture(conn)
        await check_confirmations_ended(conn)
        await check_copies(conn)
        await check_copies_ended(conn)
        await check_moments(conn, RUN_START, state.run.clock[0])


async def _reached(state: _World) -> set[str]:
    reached = set(state.met)
    async with await connect(TEST_URL) as conn:
        reached |= await confirmations_reached(conn)
        reached |= await copies_reached(conn)
    reached |= run_reached(state.run)
    return reached & set(MILESTONES)


async def _one_run(seed: int) -> parallel_run.Ended:
    """The seed decides every step: the start, what each task picks, the turns and
    the ids."""
    rng = parallel_run.seeded(seed, "picks")
    actions = rng.choices(ACTIONS, k=rng.randint(LEAST_ACTIONS, MOST_ACTIONS))
    due = rng.choice(DUE)
    kinds = TAKING_KINDS if due == "too few there" else COPY_KINDS
    async with started(seed, people=True) as live:
        run = live.run
        wired = live.wired
        state = _World(
            run=run,
            shops=await register_app(
                TEST_URL,
                rng.choice(EMBEDDED_FLAVOURS),
                wired,
                run.clock,
                stream(run),
                rng.choice(kinds),
            ),
            rng=rng,
            shirt=SHIRT,
            orders=[],
            left=None,
            due=due,
            met=set(),
        )
        await _start(state)
        seen = nothing_seen()

        async def every_moment(conn: Connection) -> None:
            await check_takings(conn)
            await check_what_is_left(conn)
            await check_refunds_stay_within_the_capture(conn)
            await check_confirmations(conn, seen)
            await check_copies(conn)

        async def drive() -> None:
            await _drive(state, actions)

        async def visit(picks: random.Random) -> None:
            await _visit(state, picks)

        await run_concurrently(run, wired.http, every_moment, drive, visit)
        await _check_drained(state)
        return parallel_run.Ended(run.schedule["core"]["steps"], await _reached(state))


def test_orders_that_wait_are_decided_once_whoever_comes(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    parallel_run.run_seeds(
        "confirming-runs",
        MILESTONES,
        _one_run,
        examples=examples(hypothesis_profile, 15),
        reach_dir=reach.REACH_DIR,
    )


def test_a_confirming_run_replays_the_same_steps_twice(
    migrated_test_database: str,
) -> None:
    assert_replays(_one_run)
