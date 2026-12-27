"""A buyer's cart in a storefront (docs/design-storefront.md §6): a row, found by the
random token its cookie holds. It names no person and no price. Never commits."""

import base64
import hashlib
import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import fetch_all, fetch_one, has_row, one_value

from mor.audit import Actor, ActorKind
from mor.checkout.records import SessionState
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CartId,
    CheckoutSessionId,
    StorefrontId,
    VariantId,
    new_uuid7,
)
from mor.messaging.facts import CartExpiryDueV1
from mor.messaging.store import append_fact
from mor.storefront.records import (
    CART_LIFETIME,
    MOST_LINES,
    MOST_OF_ONE,
    Cart,
    CartItem,
    LockedCart,
)


CARTS = Actor(ActorKind.SYSTEM, ActorId("cart"))


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


@dataclass(frozen=True)
class NewCart:
    """`token` is for the buyer's cookie alone: we keep its digest."""

    id: CartId
    token: str


async def open_cart(
    conn: Connection, storefront_id: StorefrontId, now: datetime, rng: random.Random
) -> NewCart:
    cart_id = CartId(new_uuid7(now, rng))
    token = base64.urlsafe_b64encode(rng.randbytes(32)).decode().rstrip("=")
    await conn.execute(
        """
        INSERT INTO cart (id, storefront_id, token_digest, changed_at)
        VALUES (%(id)s, %(storefront)s, %(digest)s, %(now)s)
        """,
        {
            "id": cart_id,
            "storefront": storefront_id,
            "digest": _digest(token),
            "now": now,
        },
    )
    due = CartExpiryDueV1(cart_id=cart_id)
    await append_fact(conn, due, CARTS, now, rng, deliver_at=now + CART_LIFETIME)
    return NewCart(cart_id, token)


@dataclass(frozen=True, kw_only=True)
class _CartRow:
    id: CartId
    storefront_id: StorefrontId
    session_id: CheckoutSessionId | None
    changed_at: datetime


async def _items(conn: Connection, cart_id: CartId) -> tuple[CartItem, ...]:
    items = await fetch_all(
        conn,
        """
        SELECT variant_id, quantity FROM cart_line WHERE cart_id = %(cart)s
        ORDER BY position, cart_id
        """,
        {"cart": cart_id},
        CartItem,
    )
    return tuple(items)


async def _is_spent(conn: Connection, row: _CartRow, now: datetime) -> bool:
    """Its time is over, or what it held is paid: the buyer starts a new one."""
    if now >= row.changed_at + CART_LIFETIME:
        return True
    if row.session_id is None:
        return False
    state = await one_value(
        conn,
        "SELECT state FROM checkout_session WHERE id = %(session)s",
        {"session": row.session_id},
        SessionState,
    )
    return state == SessionState.COMPLETED


async def cart_of(
    conn: Connection, storefront_id: StorefrontId, token: str, now: datetime
) -> Cart | None:
    """What the buyer's cookie names, for a page. None: a new cart starts empty."""
    row = await fetch_one(
        conn,
        """
        SELECT id, storefront_id, session_id, changed_at FROM cart
        WHERE token_digest = %(digest)s AND storefront_id = %(storefront)s
        """,
        {"digest": _digest(token), "storefront": storefront_id},
        _CartRow,
    )
    if row is None or await _is_spent(conn, row, now):
        return None
    return Cart(
        id=row.id,
        storefront_id=row.storefront_id,
        items=await _items(conn, row.id),
        session_id=row.session_id,
        changed_at=row.changed_at,
    )


async def lock_cart(
    conn: Connection, cart_id: CartId, now: datetime
) -> LockedCart | None:
    """The cart under its row lock, before the merchant's where a step takes both. None
    once it is spent, or deleted since the caller found it."""
    row = await fetch_one(
        conn,
        """
        SELECT id, storefront_id, session_id, changed_at FROM cart
        WHERE id = %(id)s FOR UPDATE
        """,
        {"id": cart_id},
        _CartRow,
    )
    if row is None or await _is_spent(conn, row, now):
        return None
    return LockedCart(
        id=row.id,
        storefront_id=row.storefront_id,
        items=await _items(conn, row.id),
        session_id=row.session_id,
        changed_at=row.changed_at,
    )


@dataclass(frozen=True)
class CartSet:
    pass


@dataclass(frozen=True)
class CartRefused:
    reason: Literal["too_many_lines", "too_many_of_one"]


async def set_quantity(
    conn: Connection,
    cart: LockedCart,
    variant_id: VariantId,
    quantity: int,
    now: datetime,
) -> CartSet | CartRefused:
    """So many of the variant from now; 0 takes it out. Whether it can be sold is asked
    once a checkout starts."""
    if quantity > MOST_OF_ONE:
        return CartRefused("too_many_of_one")
    held = {item.variant_id for item in cart.items}
    line = {"cart": cart.id, "variant": variant_id, "quantity": quantity}
    if quantity <= 0:
        await conn.execute(
            "DELETE FROM cart_line WHERE cart_id = %(cart)s"
            " AND variant_id = %(variant)s",
            {"cart": cart.id, "variant": variant_id},
        )
    elif variant_id in held:
        await conn.execute(
            "UPDATE cart_line SET quantity = %(quantity)s"
            " WHERE cart_id = %(cart)s AND variant_id = %(variant)s",
            line,
        )
    elif len(held) >= MOST_LINES:
        return CartRefused("too_many_lines")
    else:
        await conn.execute(
            """
            INSERT INTO cart_line (cart_id, variant_id, position, quantity)
            VALUES (%(cart)s, %(variant)s,
                    (SELECT coalesce(max(position), 0) + 1 FROM cart_line
                     WHERE cart_id = %(cart)s),
                    %(quantity)s)
            """,
            line,
        )
    await conn.execute(
        "UPDATE cart SET changed_at = %(now)s WHERE id = %(cart)s",
        {"now": now, "cart": cart.id},
    )
    return CartSet()


async def name_session(
    conn: Connection, cart: LockedCart, session_id: CheckoutSessionId
) -> None:
    await conn.execute(
        "UPDATE cart SET session_id = %(session)s WHERE id = %(cart)s",
        {"session": session_id, "cart": cart.id},
    )


async def expire_cart(
    conn: Connection, due: CartExpiryDueV1, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `cart_expire`. One that changed since is looked at again when its time
    is over. Its sessions stay."""
    row = await fetch_one(
        conn,
        """
        SELECT id, storefront_id, session_id, changed_at FROM cart
        WHERE id = %(id)s FOR UPDATE
        """,
        {"id": due.cart_id},
        _CartRow,
    )
    if row is None:
        return Stale()
    ends_at = row.changed_at + CART_LIFETIME
    if now < ends_at:
        await append_fact(conn, due, CARTS, now, rng, deliver_at=ends_at)
        return Applied()
    await conn.execute(
        """
        WITH gone AS (
          SELECT cart_id, variant_id FROM cart_line WHERE cart_id = %(cart)s
          ORDER BY cart_id, variant_id FOR UPDATE
        )
        DELETE FROM cart_line l USING gone
        WHERE l.cart_id = gone.cart_id AND l.variant_id = gone.variant_id
        """,
        {"cart": row.id},
    )
    removed = await has_row(
        conn, "DELETE FROM cart WHERE id = %(cart)s RETURNING id", {"cart": row.id}
    )
    assert removed, "locked above"
    return Applied()
