"""Order copies for the serial and the concurrent runs (docs/design-in-shop.md §4): what
goes wrong on the way to the shop, and the person who ends what no lookup can."""

import random
import uuid
from datetime import datetime
from typing import Literal

from postgresql_kit.connection import transaction
from postgresql_kit.rows import all_values, one_value

from mor.db.connect import Connection
from mor.ids import OrderCopyId
from mor.messaging.guard import DuplicateGuard
from mor.order_copies.flow import AskedAgain, Retry, ask_again
from mor.order_copies.records import Keeping
from mor.order_copies.store import read_copy
from mor.shops.records import CopyStock, OrderCopies
from tests.flow.entering_actions import MERCHANT


# What the shops of a run do with an order of ours; None: they take none.
COPY_KINDS: tuple[OrderCopies | None, ...] = (
    None,
    OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.VENDOR_CONSTRAINT),
    OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.COMPENSABLE),
    OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.NONE),
    OrderCopies(CopyStock.RECORDS_ONLY, DuplicateGuard.COMPENSABLE),
)


def a_keeping(copies: OrderCopies, picks: random.Random) -> Keeping:
    """What a merchant chose, of a shop that gets copies."""
    if copies.stock == CopyStock.TAKES_STOCK and picks.random() < 0.4:
        return Keeping.ONCE_TAKEN
    return Keeping.ONCE_CONFIRMED


# What meets the first request for a copy.
type OnTheWay = Literal[
    "nothing",
    "fail_500",
    "timeout_after_work",
    "rate_limited",
    "too few there",
    "the worker dies before",
    "the worker dies after",
    "a word first",
    "a word before its stock is read",
    "a word before that confirms it",
]
ON_THE_WAY: tuple[OnTheWay, ...] = (
    "nothing",
    "nothing",
    "fail_500",
    "timeout_after_work",
    "timeout_after_work",
    "rate_limited",
    "too few there",
    "too few there",
    "the worker dies before",
    "the worker dies after",
    "a word first",
    "a word before its stock is read",
    "a word before its stock is read",
    "a word before that confirms it",
    "a word before that confirms it",
)
# After which the scene goes on with what is due.
STILL_DUE: tuple[OnTheWay, ...] = (
    "a word first",
    "a word before its stock is read",
    "a word before that confirms it",
)


async def orders_open_there(conn: Connection, copy_id: OrderCopyId) -> int:
    """What a person sees in the shop's admin."""
    return await one_value(
        conn,
        """
        SELECT count(*) FROM fake_vendor.shop_fake_order
        WHERE reference = %(copy)s::text AND NOT cancelled
        """,
        {"copy": copy_id},
        int,
    )


async def a_person_ends_what_is_left(
    conn: Connection, now: datetime, rng: random.Random
) -> int:
    """Has each copy that waits for them, or failed, looked at once more, or made where
    they see that there is none. The number asked again."""
    asked = 0
    for found in await all_values(
        conn,
        """
        SELECT id FROM order_copy WHERE state IN ('needs_person', 'failed')
        ORDER BY id
        """,
        {},
        uuid.UUID,
    ):
        copy = await read_copy(conn, OrderCopyId(found))
        there = await orders_open_there(conn, copy.id)
        how: Retry = "make" if there == 0 and copy.made_number is None else "look"
        async with transaction(conn):
            said = await ask_again(conn, copy.id, how, MERCHANT, now, rng)
        asked += isinstance(said, AskedAgain)
    return asked
