"""Checkout sessions in the database. Persistence functions take the
connection first and never commit: a session and its
`checkout_session_created` commit together."""

import random
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_one, one_value
from psycopg.rows import class_row
from sync_kit.postgresql import notify_topic

from mor.audit import Actor
from mor.carriers.records import Parcel
from mor.checkout.addresses import Address
from mor.checkout.records import (
    SESSION_LIFETIME,
    AfterPayment,
    CheckoutSession,
    Customs,
    LockedSession,
    SessionDraft,
    SessionState,
    SoldLine,
)
from mor.db.connect import Connection
from mor.ids import (
    CheckoutAddressId,
    CheckoutSessionId,
    CountryCode,
    GoodsCategory,
    HsCode,
    MakerId,
    MerchantId,
    MerchantSku,
    QuoteId,
    ShopConnectionId,
    SkuClassificationId,
    StorefrontId,
    VariantId,
    new_uuid7,
)
from mor.live_topics import checkout_topic
from mor.messaging.facts import CheckoutSessionCreatedV1, CheckoutSessionExpiryDueV1
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency


async def create_session(
    conn: Connection,
    merchant_id: MerchantId,
    draft: SessionDraft,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> CheckoutSession:
    session_id = CheckoutSessionId(new_uuid7(now, rng))
    expires_at = now + SESSION_LIFETIME
    parcel = draft.parcel
    await conn.execute(
        """
        INSERT INTO checkout_session
          (id, merchant_id, state, merchant_reference, return_url, cancel_url,
           after_payment, weight_g, length_mm, width_mm, height_mm, created_at,
           expires_at, actor_kind, actor_id, storefront_id, connection_id, country,
           framed_by)
        VALUES (%(session_id)s, %(merchant_id)s, 'open', %(merchant_reference)s,
            %(return_url)s, %(cancel_url)s, %(after_payment)s, %(weight_g)s,
            %(length_mm)s, %(width_mm)s, %(height_mm)s, %(now)s, %(expires_at)s,
            %(kind)s, %(id)s, %(storefront_id)s, %(connection_id)s, %(country)s,
            %(framed_by)s)
        """,
        {
            "session_id": session_id,
            "merchant_id": merchant_id,
            "merchant_reference": draft.merchant_reference,
            "return_url": draft.return_url,
            "cancel_url": draft.cancel_url,
            "after_payment": draft.after_payment.value,
            "weight_g": parcel.weight_g,
            "length_mm": parcel.length_mm,
            "width_mm": parcel.width_mm,
            "height_mm": parcel.height_mm,
            "now": now,
            "expires_at": expires_at,
            "kind": actor.kind.value,
            "id": actor.id,
            "storefront_id": draft.storefront_id,
            "connection_id": draft.connection_id,
            "country": draft.country,
            "framed_by": draft.framed_by,
        },
    )
    for line_no, line in enumerate(draft.lines):
        await conn.execute(
            """
            INSERT INTO checkout_session_line
              (session_id, line_no, name, quantity, unit_price_minor, currency,
               category, merchant_sku, customs_description, origin_country,
               weight_g, merchant_hs_code, classification_id, hs_code, maker_id,
               variant_id)
            VALUES (%(session_id)s, %(line_no)s, %(name)s, %(quantity)s,
                %(unit_price_minor)s, %(currency)s, %(category)s, %(merchant_sku)s,
                %(customs_description)s, %(origin_country)s, %(weight_g)s,
                %(merchant_hs_code)s, %(classification_id)s, %(hs_code)s,
                %(maker_id)s, %(variant_id)s)
            """,
            {
                "session_id": session_id,
                "line_no": line_no,
                "name": line.name,
                "quantity": line.quantity,
                "unit_price_minor": line.unit_price.amount_minor,
                "currency": line.unit_price.currency.value,
                "category": line.category,
                "merchant_sku": line.merchant_sku,
                "customs_description": line.customs.description,
                "origin_country": line.customs.origin_country,
                "weight_g": line.customs.weight_g,
                "merchant_hs_code": line.customs.merchant_hs_code,
                "classification_id": line.classification_id,
                "hs_code": line.customs.hs_code,
                "maker_id": line.maker_id,
                "variant_id": line.variant_id,
            },
        )
    await append_fact(
        conn,
        CheckoutSessionCreatedV1(
            checkout_session_id=session_id, merchant_id=merchant_id
        ),
        actor,
        now,
        rng,
    )
    # Time only starts the step; it expires the session under its lock.
    await append_fact(
        conn,
        CheckoutSessionExpiryDueV1(checkout_session_id=session_id),
        actor,
        now,
        rng,
        deliver_at=expires_at,
    )
    return CheckoutSession(
        id=session_id,
        merchant_id=merchant_id,
        state=SessionState.OPEN,
        lines=draft.lines,
        parcel=draft.parcel,
        merchant_reference=draft.merchant_reference,
        return_url=draft.return_url,
        cancel_url=draft.cancel_url,
        after_payment=draft.after_payment,
        storefront_id=draft.storefront_id,
        connection_id=draft.connection_id,
        country=draft.country,
        framed_by=draft.framed_by,
        created_at=now,
        expires_at=expires_at,
        address_id=None,
        quote_id=None,
    )


@dataclass(frozen=True, kw_only=True)
class _SessionRow:
    id: CheckoutSessionId
    merchant_id: MerchantId
    state: SessionState
    merchant_reference: str | None
    return_url: str
    cancel_url: str
    after_payment: AfterPayment
    weight_g: int
    length_mm: int
    width_mm: int
    height_mm: int
    created_at: datetime
    expires_at: datetime
    address_id: CheckoutAddressId | None
    quote_id: QuoteId | None
    storefront_id: StorefrontId | None
    connection_id: ShopConnectionId | None
    country: CountryCode | None
    framed_by: str | None


@dataclass(frozen=True, kw_only=True)
class _LineRow:
    name: str
    quantity: int
    unit_price_minor: int
    currency: Currency
    category: GoodsCategory
    merchant_sku: MerchantSku
    customs_description: str
    origin_country: CountryCode
    weight_g: int
    merchant_hs_code: HsCode | None
    classification_id: SkuClassificationId
    hs_code: HsCode
    maker_id: MakerId | None
    variant_id: VariantId | None


async def _session(conn: Connection, row: _SessionRow | None) -> CheckoutSession | None:
    if row is None:
        return None
    async with conn.cursor(row_factory=class_row(_LineRow)) as cur:
        await cur.execute(
            """
            SELECT name, quantity, unit_price_minor, currency, category,
                   merchant_sku, customs_description, origin_country, weight_g,
                   merchant_hs_code, classification_id, hs_code, maker_id,
                   variant_id
            FROM checkout_session_line WHERE session_id = %(id)s ORDER BY line_no
            """,
            {"id": row.id},
        )
        line_rows = await cur.fetchall()
    lines: list[SoldLine] = []
    for line in line_rows:
        lines.append(
            SoldLine(
                name=line.name,
                quantity=line.quantity,
                unit_price=Money(line.unit_price_minor, line.currency),
                category=line.category,
                merchant_sku=line.merchant_sku,
                customs=Customs(
                    description=line.customs_description,
                    origin_country=line.origin_country,
                    weight_g=line.weight_g,
                    hs_code=line.hs_code,
                    merchant_hs_code=line.merchant_hs_code,
                ),
                classification_id=line.classification_id,
                maker_id=line.maker_id,
                variant_id=line.variant_id,
            )
        )
    return CheckoutSession(
        id=row.id,
        merchant_id=row.merchant_id,
        state=row.state,
        lines=tuple(lines),
        parcel=Parcel(
            weight_g=row.weight_g,
            length_mm=row.length_mm,
            width_mm=row.width_mm,
            height_mm=row.height_mm,
        ),
        merchant_reference=row.merchant_reference,
        return_url=row.return_url,
        cancel_url=row.cancel_url,
        after_payment=row.after_payment,
        storefront_id=row.storefront_id,
        connection_id=row.connection_id,
        country=row.country,
        framed_by=row.framed_by,
        created_at=row.created_at,
        expires_at=row.expires_at,
        address_id=row.address_id,
        quote_id=row.quote_id,
    )


_SESSION_COLUMNS = """
id, merchant_id, state, merchant_reference, return_url, cancel_url,
after_payment, weight_g, length_mm, width_mm, height_mm, created_at,
expires_at, address_id, quote_id, storefront_id, connection_id, country,
framed_by
"""


async def read_session(
    conn: Connection, merchant_id: MerchantId, session_id: CheckoutSessionId
) -> CheckoutSession | None:
    """The merchant's own session; another merchant's reads as none."""
    async with conn.cursor(row_factory=class_row(_SessionRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_SESSION_COLUMNS}
            FROM checkout_session WHERE id = %(session_id)s AND merchant_id =
                %(merchant_id)s
            """,
            {"session_id": session_id, "merchant_id": merchant_id},
        )
        row = await cur.fetchone()
    return await _session(conn, row)


async def find_session(
    conn: Connection, session_id: CheckoutSessionId
) -> CheckoutSession | None:
    """A session by its id alone: the buyer's link is its own bearer token."""
    async with conn.cursor(row_factory=class_row(_SessionRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_SESSION_COLUMNS}
            FROM checkout_session WHERE id = %(session_id)s
            """,
            {"session_id": session_id},
        )
        row = await cur.fetchone()
    return await _session(conn, row)


async def session_by_id(
    conn: Connection, session_id: CheckoutSessionId
) -> CheckoutSession:
    """For an id of ours, so it is there. One from outside: `find_session`."""
    found = await find_session(conn, session_id)
    assert found is not None, session_id
    return found


async def lock_session(
    conn: Connection, session_id: CheckoutSessionId
) -> LockedSession | None:
    """The session under its row lock, for a step that changes it."""
    async with conn.cursor(row_factory=class_row(_SessionRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_SESSION_COLUMNS}
            FROM checkout_session WHERE id = %(session_id)s FOR UPDATE
            """,
            {"session_id": session_id},
        )
        row = await cur.fetchone()
    found = await _session(conn, row)
    return None if found is None else LockedSession(found)


async def set_session_state(
    conn: Connection,
    session: LockedSession,
    state: SessionState,
    address_id: CheckoutAddressId | None,
    quote_id: QuoteId | None,
) -> None:
    """Never commits."""
    await conn.execute(
        """
        UPDATE checkout_session SET state = %(state)s, address_id = %(address_id)s,
            quote_id = %(quote_id)s
        WHERE id = %(id)s
        """,
        {
            "state": state.value,
            "address_id": address_id,
            "quote_id": quote_id,
            "id": session.id,
        },
    )
    await notify_topic(conn, checkout_topic(session.id))


async def add_address(
    conn: Connection,
    session: LockedSession,
    address: Address,
    now: datetime,
    rng: random.Random,
) -> CheckoutAddressId:
    """A new address for the session; addresses are never changed. The
    caller has counted them under the session's lock. Never commits."""
    address_id = CheckoutAddressId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO checkout_address
          (id, session_id, name, email, phone_dial_code, phone_number, line1,
           line2, city, region, postcode, country, created_at)
        VALUES (%(id)s, %(session_id)s, %(name)s, %(email)s, %(phone_dial_code)s,
            %(phone_number)s, %(line1)s, %(line2)s, %(city)s, %(region)s, %(postcode)s,
            %(country)s, %(created_at)s)
        """,
        {
            "id": address_id,
            "session_id": session.id,
            "name": address.name,
            "email": address.email,
            "phone_dial_code": address.phone_dial_code,
            "phone_number": address.phone_number,
            "line1": address.line1,
            "line2": address.line2,
            "city": address.city,
            "region": address.region,
            "postcode": address.postcode,
            "country": address.country,
            "created_at": now,
        },
    )
    return address_id


async def address_count(conn: Connection, session_id: CheckoutSessionId) -> int:
    return await one_value(
        conn,
        "SELECT count(*) FROM checkout_address WHERE session_id = %(session)s",
        {"session": session_id},
        int,
    )


async def find_address(
    conn: Connection, address_id: CheckoutAddressId
) -> Address | None:
    """None: erased since its checkout ended (`mor.checkout.erasure`)."""
    return await fetch_one(
        conn,
        """
        SELECT name, email, phone_dial_code, phone_number, line1, line2, city,
               region, postcode, country
        FROM checkout_address WHERE id = %(address_id)s AND erased_at IS NULL
        """,
        {"address_id": address_id},
        Address,
    )


async def read_address(conn: Connection, address_id: CheckoutAddressId) -> Address:
    """An order's, which is never erased. Another's: `find_address`, or its country."""
    found = await find_address(conn, address_id)
    assert found is not None, address_id
    return found


async def address_country(
    conn: Connection, address_id: CheckoutAddressId
) -> CountryCode:
    """It stays when the address is erased."""
    return CountryCode(
        await one_value(
            conn,
            "SELECT country FROM checkout_address WHERE id = %(address_id)s",
            {"address_id": address_id},
            str,
        )
    )


@dataclass(frozen=True, kw_only=True)
class SessionSummary:
    """One row of the staff page's session list."""

    id: CheckoutSessionId
    merchant_name: str
    state: SessionState
    created_at: datetime
    country: CountryCode | None
    quote_id: QuoteId | None
    open_waits: int  # lookups the current address still waits on


async def recent_sessions(conn: Connection, limit: int) -> list[SessionSummary]:
    async with conn.cursor(row_factory=class_row(SessionSummary)) as cur:
        await cur.execute(
            """
            SELECT s.id, m.display_name AS merchant_name, s.state,
                   s.created_at, a.country, s.quote_id,
                   (SELECT count(*) FROM quote_wait w
                      LEFT JOIN duty_lookup d ON d.id = w.duty_lookup_id
                      LEFT JOIN shipping_price_lookup p
                        ON p.id = w.shipping_price_lookup_id
                    WHERE w.address_id = s.address_id
                      AND (d.state = 'requested' OR p.state = 'requested')
                   )::int AS open_waits
            FROM checkout_session s
            JOIN merchant m ON m.id = s.merchant_id
            LEFT JOIN checkout_address a ON a.id = s.address_id
            ORDER BY s.created_at DESC, s.id DESC LIMIT %(limit)s
            """,
            {"limit": limit},
        )
        return await cur.fetchall()


async def address_countries(
    conn: Connection, session_id: CheckoutSessionId
) -> dict[str, CountryCode]:
    """Each of the session's addresses (id in hex) to its country only."""
    async with conn.cursor(row_factory=class_row(_AddressCountryRow)) as cur:
        await cur.execute(
            "SELECT id, country FROM checkout_address WHERE session_id = %(session_id)s"
            " ORDER BY id",
            {"session_id": session_id},
        )
        found = await cur.fetchall()
    countries: dict[str, CountryCode] = {}
    for address in found:
        countries[address.id.hex] = address.country
    return countries


@dataclass(frozen=True)
class _AddressCountryRow:
    id: CheckoutAddressId
    country: CountryCode
