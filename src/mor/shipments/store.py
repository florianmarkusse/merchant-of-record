"""Shipments in the database (docs/design-shipments.md §5): the shipment,
its customs lines, its requests to the carrier and its documents.
Persistence functions take the connection first and never commit."""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from postgresql_kit.rows import has_row, maybe_value, one_row, one_value
from psycopg.rows import class_row

from mor.carriers.accounts import read_carrier_account
from mor.carriers.port import CustomsItem, Incoterm, Label
from mor.carriers.records import CarrierAccount, CarrierTrackingMode, Parcel
from mor.db.connect import Connection
from mor.ids import (
    CarrierAccountId,
    CarrierCode,
    CarrierEventId,
    CarrierIdempotencyKey,
    CarrierRequestId,
    CheckoutAddressId,
    CorrectionNumber,
    CountryCode,
    ExportDeclarationNo,
    HsCode,
    MarketLoadId,
    MerchantId,
    MerchantReturnChoiceId,
    MerchantShipFromId,
    OrderId,
    ReturnRequestId,
    ServiceCode,
    ShipmentId,
    TrackingNumber,
    new_uuid7,
)
from mor.messaging.facts import CarrierEventReceivedV2
from mor.messaging.guard import VendorRequestState
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.shipments.records import (
    WITH_LABEL,
    BookingState,
    CancellationState,
    CarrierOperation,
    DocumentKind,
    Journey,
    LockedShipment,
    OfReturn,
    PollingState,
    ReachedMilestone,
    Shipment,
    ShipmentEvent,
    ShipmentFailure,
    ShipmentMilestone,
    ToBuyer,
    TrackingStatus,
)


PDF = "application/pdf"


@dataclass(frozen=True, kw_only=True)
class _ShipmentRow:
    id: ShipmentId
    order_id: OrderId
    sequence: int
    carrier: CarrierCode
    carrier_account_id: CarrierAccountId | None
    service: ServiceCode
    market_load_id: MarketLoadId
    weight_g: int
    length_mm: int
    width_mm: int
    height_mm: int
    ship_from_id: MerchantShipFromId | None
    receiver_address_id: CheckoutAddressId | None
    return_id: ReturnRequestId | None
    shipper_address_id: CheckoutAddressId | None
    receiver_choice_id: MerchantReturnChoiceId | None
    incoterm: Incoterm
    booking_state: BookingState
    failure: ShipmentFailure | None
    detail: str | None
    tracking_status: TrackingStatus
    return_window_ends_at: datetime | None
    polling_state: PollingState
    polling_since: datetime | None
    poll_number: int
    tracking_number: TrackingNumber | None
    export_declaration_no: ExportDeclarationNo | None
    created_at: datetime
    updated_at: datetime


def _journey(row: _ShipmentRow) -> Journey:
    """`shipment_route`, a CHECK, keeps the two apart."""
    if row.return_id is None:
        assert row.ship_from_id is not None
        assert row.receiver_address_id is not None
        return ToBuyer(row.ship_from_id, row.receiver_address_id)
    assert row.shipper_address_id is not None
    assert row.receiver_choice_id is not None
    return OfReturn(row.return_id, row.shipper_address_id, row.receiver_choice_id)


def _shipment(row: _ShipmentRow) -> Shipment:
    return Shipment(
        id=row.id,
        order_id=row.order_id,
        sequence=row.sequence,
        carrier=row.carrier,
        carrier_account_id=row.carrier_account_id,
        service=row.service,
        market_load_id=row.market_load_id,
        parcel=Parcel(
            weight_g=row.weight_g,
            length_mm=row.length_mm,
            width_mm=row.width_mm,
            height_mm=row.height_mm,
        ),
        journey=_journey(row),
        incoterm=row.incoterm,
        booking_state=row.booking_state,
        failure=row.failure,
        detail=row.detail,
        tracking_status=row.tracking_status,
        return_window_ends_at=row.return_window_ends_at,
        polling_state=row.polling_state,
        polling_since=row.polling_since,
        poll_number=row.poll_number,
        tracking_number=row.tracking_number,
        export_declaration_no=row.export_declaration_no,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@dataclass(frozen=True, kw_only=True)
class NewShipment:
    """What `insert_shipment` writes: the shipment as it starts."""

    order_id: OrderId
    sequence: int
    carrier: CarrierCode
    carrier_account_id: CarrierAccountId | None
    service: ServiceCode
    market_load_id: MarketLoadId
    parcel: Parcel
    journey: Journey
    incoterm: Incoterm
    booking_state: Literal[BookingState.BOOKING, BookingState.LABEL_FAILED]
    failure: ShipmentFailure | None
    detail: str | None


async def insert_shipment(
    conn: Connection, new: NewShipment, now: datetime, rng: random.Random
) -> ShipmentId | None:
    """The shipment, unless the order step has one: none then (its unique
    key decides, never a read first)."""
    shipment_id = ShipmentId(new_uuid7(now, rng))
    parcel = new.parcel
    match new.journey:
        case ToBuyer() as out:
            to_buyer, of_return = out, None
        case OfReturn() as back:
            to_buyer, of_return = None, back
    inserted = await has_row(
        conn,
        """
        INSERT INTO shipment
          (id, order_id, sequence, carrier, carrier_account_id, service,
           market_load_id, weight_g, length_mm, width_mm, height_mm,
           ship_from_id, receiver_address_id, return_id, shipper_address_id,
           receiver_choice_id, incoterm, booking_state, failure,
           detail, tracking_status, polling_state, poll_number, created_at,
           updated_at)
        VALUES (%(id)s, %(order_id)s, %(sequence)s, %(carrier)s,
                %(account_id)s, %(service)s, %(load_id)s, %(weight_g)s,
                %(length_mm)s, %(width_mm)s, %(height_mm)s, %(ship_from_id)s,
                %(address_id)s, %(return_id)s, %(shipper_address_id)s,
                %(receiver_choice_id)s, %(incoterm)s, %(booking_state)s, %(failure)s,
                %(detail)s, %(tracking_status)s, %(polling_state)s, 0, %(now)s,
                %(now)s)
        ON CONFLICT (order_id, sequence) DO NOTHING
        RETURNING id
        """,
        {
            "id": shipment_id,
            "order_id": new.order_id,
            "sequence": new.sequence,
            "carrier": new.carrier,
            "account_id": new.carrier_account_id,
            "service": new.service,
            "load_id": new.market_load_id,
            "weight_g": parcel.weight_g,
            "length_mm": parcel.length_mm,
            "width_mm": parcel.width_mm,
            "height_mm": parcel.height_mm,
            "ship_from_id": to_buyer.ship_from_id if to_buyer else None,
            "address_id": to_buyer.receiver_address_id if to_buyer else None,
            "return_id": of_return.return_id if of_return else None,
            "shipper_address_id": of_return.shipper_address_id if of_return else None,
            "receiver_choice_id": of_return.receiver_choice_id if of_return else None,
            "incoterm": new.incoterm,
            "booking_state": new.booking_state,
            "failure": new.failure,
            "detail": new.detail,
            "tracking_status": TrackingStatus.NONE,
            "polling_state": PollingState.NOT_POLLED,
            "now": now,
        },
    )
    if not inserted:
        return None
    return shipment_id


async def insert_customs_lines(
    conn: Connection, shipment_id: ShipmentId, lines: list[CustomsItem]
) -> None:
    for line_no, line in enumerate(lines):
        await conn.execute(
            """
            INSERT INTO shipment_customs_line
              (shipment_id, line_no, description, hs_code, origin, quantity,
               value_minor, currency)
            VALUES (%(shipment_id)s, %(line_no)s, %(description)s, %(hs_code)s,
                %(origin)s, %(quantity)s, %(value_minor)s, %(currency)s)
            """,
            {
                "shipment_id": shipment_id,
                "line_no": line_no,
                "description": line.description,
                "hs_code": line.hs_code,
                "origin": line.origin,
                "quantity": line.quantity,
                "value_minor": line.value.amount_minor,
                "currency": line.value.currency,
            },
        )


@dataclass(frozen=True, kw_only=True)
class _CustomsRow:
    description: str
    hs_code: HsCode
    origin: CountryCode
    quantity: int
    value_minor: int
    currency: Currency


async def customs_lines(conn: Connection, shipment_id: ShipmentId) -> list[CustomsItem]:
    async with conn.cursor(row_factory=class_row(_CustomsRow)) as cur:
        await cur.execute(
            """
            SELECT description, hs_code, origin, quantity, value_minor, currency
            FROM shipment_customs_line WHERE shipment_id = %(shipment_id)s ORDER BY
                line_no
            """,
            {"shipment_id": shipment_id},
        )
        rows = await cur.fetchall()
    lines: list[CustomsItem] = []
    for row in rows:
        lines.append(
            CustomsItem(
                description=row.description,
                hs_code=row.hs_code,
                origin=row.origin,
                quantity=row.quantity,
                value=Money(row.value_minor, row.currency),
            )
        )
    return lines


_SHIPMENT_COLUMNS = """
id, order_id, sequence, carrier, carrier_account_id, service,
market_load_id, weight_g, length_mm, width_mm, height_mm, ship_from_id,
receiver_address_id, return_id, shipper_address_id, receiver_choice_id, incoterm,
booking_state, failure, detail,
tracking_status, return_window_ends_at, polling_state, polling_since,
poll_number, tracking_number, export_declaration_no, created_at, updated_at
"""


async def lock_shipment(conn: Connection, shipment_id: ShipmentId) -> LockedShipment:
    """The shipment under its row lock, for a step that changes it. Every
    caller holds an id a fact or a page named, which a foreign key keeps."""
    row = await one_row(
        conn,
        f"""
        SELECT {_SHIPMENT_COLUMNS}
        FROM shipment WHERE id = %(shipment)s FOR UPDATE
        """,
        {"shipment": shipment_id},
        _ShipmentRow,
    )
    return LockedShipment(_shipment(row))


async def booked_account(conn: Connection, shipment: Shipment) -> CarrierAccount:
    """A shipment in booking or with a label has an account by the shipment CHECK."""
    assert shipment.carrier_account_id is not None, shipment.id
    return await read_carrier_account(conn, shipment.carrier_account_id)


async def find_shipment(conn: Connection, shipment_id: ShipmentId) -> Shipment | None:
    """The shipment as it is now, for a page: a link may name none."""
    async with conn.cursor(row_factory=class_row(_ShipmentRow)) as cur:
        await cur.execute(
            f"SELECT {_SHIPMENT_COLUMNS} FROM shipment WHERE id = %(shipment)s",
            {"shipment": shipment_id},
        )
        row = await cur.fetchone()
    return None if row is None else _shipment(row)


async def read_shipment(conn: Connection, shipment_id: ShipmentId) -> Shipment:
    """For an id of ours, so it is there. One from outside: `find_shipment`."""
    found = await find_shipment(conn, shipment_id)
    assert found is not None, shipment_id
    return found


async def order_shipment(conn: Connection, order_id: OrderId) -> Shipment | None:
    """The order's outbound shipment, once it exists."""
    async with conn.cursor(row_factory=class_row(_ShipmentRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_SHIPMENT_COLUMNS}
            FROM shipment WHERE order_id = %(order_id)s AND sequence = 0
            """,
            {"order_id": order_id},
        )
        row = await cur.fetchone()
    return None if row is None else _shipment(row)


async def lock_return_shipment(
    conn: Connection, return_id: ReturnRequestId
) -> LockedShipment | None:
    """The return's shipment under its row lock, once it exists. The caller holds the
    return's lock, under which it is made."""
    async with conn.cursor(row_factory=class_row(_ShipmentRow)) as cur:
        await cur.execute(
            f"""
            SELECT {_SHIPMENT_COLUMNS}
            FROM shipment WHERE return_id = %(return_id)s FOR UPDATE
            """,
            {"return_id": return_id},
        )
        row = await cur.fetchone()
    return None if row is None else LockedShipment(_shipment(row))


async def next_sequence(conn: Connection, order_id: OrderId) -> int:
    """Under the order's lock."""
    return await one_value(
        conn,
        "SELECT coalesce(max(sequence), 0) + 1 FROM shipment"
        " WHERE order_id = %(order_id)s",
        {"order_id": order_id},
        int,
    )


async def set_booking(
    conn: Connection,
    shipment: LockedShipment,
    state: BookingState,
    now: datetime,
    *,
    failure: ShipmentFailure | None = None,
    detail: str | None = None,
    tracking_number: TrackingNumber | None = None,
    export_declaration_no: ExportDeclarationNo | None = None,
    carrier_account_id: CarrierAccountId | None = None,
) -> None:
    """The booking state, with what goes with it: a failure and a detail are of
    this state alone. The numbers and the account stay as they are unless given."""
    await conn.execute(
        """
        UPDATE shipment
        SET booking_state = %(state)s, failure = %(failure)s,
            detail = %(detail)s,
            tracking_number = coalesce(%(tracking_number)s, tracking_number),
            export_declaration_no
              = coalesce(%(export_declaration_no)s, export_declaration_no),
            carrier_account_id
              = coalesce(%(carrier_account_id)s, carrier_account_id),
            updated_at = %(now)s
        WHERE id = %(id)s
        """,
        {
            "state": state,
            "failure": failure,
            "detail": detail,
            "tracking_number": tracking_number,
            "export_declaration_no": export_declaration_no,
            "carrier_account_id": carrier_account_id,
            "now": now,
            "id": shipment.id,
        },
    )


# --- what the carrier said ------------------------------------------------


async def insert_event(conn: Connection, received: CarrierEventReceivedV2) -> bool:
    """The event, once by the carrier's id: false when it is recorded
    already. It was received when the bytes that brought it were."""
    return await has_row(
        conn,
        """
        INSERT INTO shipment_event
          (shipment_id, carrier_event_id, kind, carrier_code, occurred_at,
           received_at, inbox_id)
        SELECT %(shipment_id)s, %(carrier_event_id)s, %(kind)s, %(carrier_code)s,
               %(occurred_at)s, i.received_at, i.id
        FROM carrier_inbox i WHERE i.id = %(inbox_id)s
        ON CONFLICT (shipment_id, carrier_event_id) DO NOTHING
        RETURNING carrier_event_id
        """,
        {
            "shipment_id": received.shipment_id,
            "carrier_event_id": received.carrier_event_id,
            "kind": received.kind,
            "carrier_code": received.carrier_code,
            "occurred_at": received.occurred_at,
            "inbox_id": received.inbox_id,
        },
    )


async def shipment_events(
    conn: Connection, shipment_id: ShipmentId
) -> list[ShipmentEvent]:
    """Every event recorded for the shipment, by the carrier's id, each as the
    last run of a rule read it (mor.shipments.rule_run)."""
    async with conn.cursor(row_factory=class_row(ShipmentEvent)) as cur:
        await cur.execute(
            """
            SELECT e.carrier_event_id, coalesce(r.kind, e.kind) AS kind,
                   coalesce(r.occurred_at, e.occurred_at) AS occurred_at,
                   e.received_at
            FROM shipment_event e
            LEFT JOIN shipment_event_reading r
              ON r.shipment_id = e.shipment_id
             AND r.carrier_event_id = e.carrier_event_id
             AND r.correction_number = (
               SELECT max(l.correction_number) FROM shipment_event_reading l
               WHERE l.shipment_id = e.shipment_id
                 AND l.carrier_event_id = e.carrier_event_id)
            WHERE e.shipment_id = %(shipment_id)s
            ORDER BY e.carrier_event_id
            """,
            {"shipment_id": shipment_id},
        )
        return await cur.fetchall()


@dataclass(frozen=True)
class _LabelledShipment:
    id: ShipmentId


async def labelled_shipments(conn: Connection) -> list[ShipmentId]:
    """Every shipment a carrier may have said something about."""
    async with conn.cursor(row_factory=class_row(_LabelledShipment)) as cur:
        await cur.execute(
            "SELECT id FROM shipment WHERE booking_state = ANY(%(with_label)s)"
            " AND tracking_number IS NOT NULL ORDER BY created_at, id",
            {"with_label": list(WITH_LABEL)},
        )
        rows = await cur.fetchall()
    found: list[ShipmentId] = []
    for row in rows:
        found.append(row.id)
    return found


async def set_tracking(
    conn: Connection,
    shipment: LockedShipment,
    status: TrackingStatus,
    return_window_ends_at: datetime | None,
    now: datetime,
) -> None:
    """What the shipment's events say of it."""
    await conn.execute(
        """
        UPDATE shipment
        SET tracking_status = %(status)s,
            return_window_ends_at = %(return_window_ends_at)s, updated_at = %(now)s
        WHERE id = %(id)s
        """,
        {
            "status": status,
            "return_window_ends_at": return_window_ends_at,
            "now": now,
            "id": shipment.id,
        },
    )


async def start_polls(conn: Connection, shipment: LockedShipment, now: datetime) -> int:
    """The shipment polled from now on: the number of its next poll."""
    number = shipment.poll_number + 1
    await conn.execute(
        """
        UPDATE shipment
        SET polling_state = %(polling)s, polling_since = %(now)s,
            poll_number = %(number)s, updated_at = %(now)s
        WHERE id = %(id)s
        """,
        {
            "polling": PollingState.POLLING,
            "number": number,
            "now": now,
            "id": shipment.id,
        },
    )
    return number


async def count_poll(conn: Connection, shipment: LockedShipment) -> int:
    """The number of the poll after this one. Not a change of the shipment a
    person reads, so `updated_at` stays."""
    number = shipment.poll_number + 1
    await conn.execute(
        "UPDATE shipment SET poll_number = %(number)s WHERE id = %(id)s",
        {"number": number, "id": shipment.id},
    )
    return number


async def end_polls(
    conn: Connection,
    shipment: LockedShipment,
    state: Literal[PollingState.OVER, PollingState.STOPPED],
    now: datetime,
) -> None:
    await conn.execute(
        """
        UPDATE shipment SET polling_state = %(state)s, updated_at = %(now)s
        WHERE id = %(id)s
        """,
        {"state": state, "now": now, "id": shipment.id},
    )


async def return_window_days(conn: Connection, shipment: Shipment) -> int:
    """The return window of the quote the order was bought on: only a made
    quote, which has one, is ever ordered."""
    return await one_value(
        conn,
        """
        SELECT q.return_window_days FROM order_ o JOIN quote q ON q.id = o.quote_id
        WHERE o.id = %(order_id)s
        """,
        {"order_id": shipment.order_id},
        int,
    )


async def return_closes_at(
    conn: Connection, return_id: ReturnRequestId
) -> datetime | None:
    """The last moment to send the return; none before its label is known. Read without
    the return's lock, which goes before the shipment's: a step that sets a later one
    schedules the close that goes with it."""
    return await maybe_value(
        conn,
        "SELECT closes_at FROM return_request WHERE id = %(return_id)s",
        {"return_id": return_id},
        datetime,
    )


async def insert_milestone(
    conn: Connection,
    shipment: LockedShipment,
    milestone: ShipmentMilestone,
    occurred_at: datetime,
    cause: CarrierEventId | CorrectionNumber,
    now: datetime,
) -> int:
    """The milestone, reached once more: its number, the next one under the
    shipment's lock. `cause`: the carrier's event or the correction that brought
    the shipment there."""
    match cause:
        case str():
            carrier_event_id, correction_number = cause, None
        case int():
            carrier_event_id, correction_number = None, cause
    return await one_value(
        conn,
        """
        INSERT INTO shipment_milestone
          (shipment_id, milestone, number, place, carrier_event_id,
           correction_number, occurred_at, reached_at)
        SELECT %(shipment_id)s, %(milestone)s,
               coalesce(max(m.number) FILTER (WHERE m.milestone = %(milestone)s), 0)
                 + 1,
               coalesce(max(m.place), 0) + 1, %(carrier_event_id)s,
               %(correction_number)s, %(occurred_at)s, %(now)s
        FROM shipment_milestone m
        WHERE m.shipment_id = %(shipment_id)s
        RETURNING number
        """,
        {
            "shipment_id": shipment.id,
            "milestone": milestone,
            "carrier_event_id": carrier_event_id,
            "correction_number": correction_number,
            "occurred_at": occurred_at,
            "now": now,
        },
        int,
    )


async def reached_milestones(
    conn: Connection, shipment_id: ShipmentId
) -> list[ReachedMilestone]:
    """The shipment's milestones in the order it reached them. By their place:
    the worker's whole batch shares one `reached_at`."""
    async with conn.cursor(row_factory=class_row(ReachedMilestone)) as cur:
        await cur.execute(
            """
            SELECT milestone, number, occurred_at, correction_number
            FROM shipment_milestone WHERE shipment_id = %(shipment_id)s
            ORDER BY place
            """,
            {"shipment_id": shipment_id},
        )
        return await cur.fetchall()


async def store_documents(
    conn: Connection, shipment_id: ShipmentId, label: Label, now: datetime
) -> None:
    """The kept label's documents, once: a shipment keeps one label."""
    for kind, body in (
        (DocumentKind.LABEL, label.label_pdf),
        (DocumentKind.COMMERCIAL_INVOICE, label.commercial_invoice_pdf),
    ):
        await conn.execute(
            """
            INSERT INTO shipment_document
              (shipment_id, kind, content_type, body, created_at)
            VALUES (%(shipment_id)s, %(kind)s, %(content_type)s, %(body)s,
                %(created_at)s)
            """,
            {
                "shipment_id": shipment_id,
                "kind": kind,
                "content_type": PDF,
                "body": body,
                "created_at": now,
            },
        )


@dataclass(frozen=True, kw_only=True)
class Document:
    content_type: str
    body: bytes


async def merchant_document(
    conn: Connection, merchant_id: MerchantId, order_id: OrderId, kind: DocumentKind
) -> Document | None:
    """The document of a merchant's own order's shipment; another
    merchant's reads as none, as does one of a label that is cancelled or to be:
    no parcel may leave with it."""
    async with conn.cursor(row_factory=class_row(Document)) as cur:
        await cur.execute(
            """
            SELECT d.content_type, d.body
            FROM shipment_document d
            JOIN shipment s ON s.id = d.shipment_id
            JOIN order_ o ON o.id = s.order_id
            WHERE o.id = %(order_id)s AND o.merchant_id = %(merchant_id)s AND s.sequence
                = 0
              AND d.kind = %(kind)s AND s.booking_state = %(labelled)s
            """,
            {
                "order_id": order_id,
                "merchant_id": merchant_id,
                "kind": kind,
                "labelled": BookingState.LABELLED,
            },
        )
        return await cur.fetchone()


# --- requests to the carrier ----------------------------------------------


@dataclass(frozen=True, kw_only=True)
class CarrierRequest:
    id: CarrierRequestId
    number: int
    idempotency_key: CarrierIdempotencyKey
    state: VendorRequestState
    sends: int
    target_tracking_number: TrackingNumber | None


async def latest_request(
    conn: Connection, shipment_id: ShipmentId, operation: CarrierOperation
) -> CarrierRequest | None:
    async with conn.cursor(row_factory=class_row(CarrierRequest)) as cur:
        await cur.execute(
            """
            SELECT id, number, idempotency_key, state, sends,
                   target_tracking_number
            FROM carrier_request
            WHERE shipment_id = %(shipment_id)s AND operation = %(operation)s
            ORDER BY number DESC LIMIT 1
            """,
            {"shipment_id": shipment_id, "operation": operation},
        )
        return await cur.fetchone()


async def refused_to_cancel(
    conn: Connection, shipment_id: ShipmentId, tracking_number: TrackingNumber
) -> bool:
    """Whether the carrier said it has the parcel under this label."""
    return await has_row(
        conn,
        """
        SELECT 1 FROM carrier_request
        WHERE shipment_id = %(shipment)s AND target_tracking_number = %(number)s
          AND state = %(refused)s
        """,
        {
            "shipment": shipment_id,
            "number": tracking_number,
            "refused": VendorRequestState.REFUSED,
        },
    )


async def new_request(
    conn: Connection,
    shipment_id: ShipmentId,
    operation: CarrierOperation,
    target: TrackingNumber | None,
    now: datetime,
    rng: random.Random,
) -> None:
    """Start the next request of this operation under the shipment's lock.
    For a newly inserted shipment the inserting transaction already owns the row."""
    request_id = CarrierRequestId(new_uuid7(now, rng))
    await conn.execute(
        """
        WITH next_request AS (
            SELECT coalesce(max(number), 0) + 1 AS number
            FROM carrier_request
            WHERE shipment_id = %(shipment_id)s AND operation = %(operation)s
        )
        INSERT INTO carrier_request
          (id, shipment_id, operation, number, idempotency_key, state,
           target_tracking_number, created_at)
        SELECT %(id)s, %(shipment_id)s, %(operation)s, number, %(key_prefix)s || number,
               %(state)s, %(target_tracking_number)s, %(created_at)s
        FROM next_request
        """,
        {
            "id": request_id,
            "shipment_id": shipment_id,
            "operation": operation,
            "key_prefix": f"ship:{shipment_id}:{operation}:",
            "state": VendorRequestState.NOT_SENT,
            "target_tracking_number": target,
            "created_at": now,
        },
    )


async def mark_sent(conn: Connection, request_id: CarrierRequestId) -> None:
    """The committed "we are about to ask" mark, before any call."""
    await conn.execute(
        "UPDATE carrier_request SET state = %(SENT)s, sends = sends + 1 WHERE id ="
        " %(request_id)s",
        {"SENT": VendorRequestState.SENT, "request_id": request_id},
    )


async def finish_request(
    conn: Connection,
    request_id: CarrierRequestId,
    state: Literal[VendorRequestState.SUCCEEDED, VendorRequestState.REFUSED],
    now: datetime,
    result: str | None = None,
) -> None:
    await conn.execute(
        """
        UPDATE carrier_request SET state = %(state)s, result = %(result)s, completed_at
            = %(now)s
        WHERE id = %(request_id)s
        """,
        {"state": state, "result": result, "now": now, "request_id": request_id},
    )


async def unsend_request(
    conn: Connection, request_id: CarrierRequestId, before: VendorRequestState
) -> None:
    """The call did nothing (`Unavailable`), so the request stands as before it, and
    the retry sends it with the same key. One sent earlier without an answer may have
    done its work."""
    await conn.execute(
        "UPDATE carrier_request SET state = %(before)s WHERE id = %(request_id)s",
        {"before": before, "request_id": request_id},
    )


# --- the staff page -----------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ShipmentSummary:
    """One row of the staff page's shipment list."""

    id: ShipmentId
    order_id: OrderId
    merchant_name: str
    carrier: CarrierCode
    service: ServiceCode
    incoterm: Incoterm
    booking_state: BookingState
    failure: ShipmentFailure | None
    detail: str | None
    tracking_status: TrackingStatus
    polling_state: PollingState
    tracking_number: TrackingNumber | None
    cancellation: CancellationState | None  # none: nobody asked
    waits_for_person: bool
    refund_unconfirmed: bool  # ended without its buyer, who is not given all back
    turned_up: bool  # delivered after its buyer was refunded for it
    refunded_without: bool  # a return no label is booked for: its buyer is refunded
    book_requests: int
    updated_at: datetime


async def recent_shipments(conn: Connection, limit: int) -> list[ShipmentSummary]:
    """The newest shipments first, and every one waiting on a person
    whatever its age: a cancelled one that travels all the same among them, and one
    that never reached its buyer until all they paid is given back. One that turned up
    after that is listed too, and waits on nobody. No label is booked for a return
    whose buyer was refunded without it, for the return or for its units."""
    async with conn.cursor(row_factory=class_row(ShipmentSummary)) as cur:
        await cur.execute(
            """
            SELECT s.id, s.order_id, m.display_name AS merchant_name, s.carrier,
                   s.service, s.incoterm, s.booking_state, s.failure, s.detail,
                   s.tracking_status, s.polling_state, s.tracking_number,
                   c.state AS cancellation, w.waits_for_person,
                   u.refund_unconfirmed, u.turned_up, u.refunded_without,
                   (SELECT count(*) FROM carrier_request r
                    WHERE r.shipment_id = s.id AND r.operation = 'book')::int
                     AS book_requests,
                   s.updated_at
            FROM shipment s
            JOIN order_ o ON o.id = s.order_id
            JOIN merchant m ON m.id = o.merchant_id
            LEFT JOIN shipment_cancellation c ON c.shipment_id = s.id
            JOIN payment_attempt a ON a.id = o.attempt_id
            CROSS JOIN LATERAL (
              SELECT coalesce(sum(f.amount_minor), 0) AS refunded,
                     coalesce(bool_or(f.reason IN ('lost', 'undeliverable')), false)
                       AS confirmed
              FROM refund f WHERE f.order_id = s.order_id
            ) r
            CROSS JOIN LATERAL (
              SELECT s.sequence = 0 AND s.booking_state = 'labelled'
                     AND s.tracking_status IN ('lost', 'returned', 'destroyed')
                     AND r.refunded < a.amount_minor AS refund_unconfirmed,
                     s.sequence = 0 AND s.tracking_status = 'delivered'
                     AND r.confirmed AS turned_up,
                     s.booking_state IN ('label_failed', 'needs_person')
                     AND s.return_id IS NOT NULL
                     AND (EXISTS (SELECT 1 FROM refund g
                                  WHERE g.return_id = s.return_id)
                          OR NOT EXISTS (
                            SELECT 1
                            FROM return_line l
                            JOIN checkout_session_line sold
                              ON sold.session_id = o.session_id
                                 AND sold.line_no = l.line_no
                            WHERE l.return_id = s.return_id
                              AND sold.quantity > (
                                SELECT coalesce(sum(b.quantity), 0)
                                FROM refund_line b JOIN refund g ON g.id = b.refund_id
                                WHERE g.order_id = s.order_id
                                  AND b.line_no = l.line_no)))
                       AS refunded_without
            ) u
            CROSS JOIN LATERAL (
              SELECT u.refund_unconfirmed
                     OR (s.booking_state IN ('label_failed', 'needs_person')
                         AND NOT u.refunded_without)
                     OR s.polling_state = 'stopped'
                     OR coalesce(c.state = 'by_hand', false)
                     OR (s.booking_state = 'cancelled'
                         AND s.tracking_status
                               NOT IN ('none', 'returned', 'destroyed'))
                       AS waits_for_person
            ) w
            WHERE w.waits_for_person OR u.turned_up
               OR s.id IN (SELECT id FROM shipment
                           ORDER BY created_at DESC, id DESC LIMIT %(limit)s)
            ORDER BY w.waits_for_person DESC, s.created_at DESC, s.id DESC
            """,
            {"limit": limit},
        )
        return await cur.fetchall()


@dataclass(frozen=True, kw_only=True)
class CarrierDates:
    """How a carrier's event dates compare with when we received them."""

    carrier: CarrierCode
    tracking_mode: CarrierTrackingMode
    events: int
    dated_ahead: int
    furthest_ahead: timedelta | None  # none: no event is dated ahead
    shortest_delay: timedelta | None  # of late; none: no event since


async def carrier_dates(conn: Connection, since: datetime) -> list[CarrierDates]:
    """Each carrier that pushes its events, and any that dated one ahead. The
    shortest delay is of the events received after `since`, so that a mistake
    that starts later is not hidden by the older ones; one dated ahead has no
    delay. By the dates as last read, so a mistake a rule run put right is no
    longer reported."""
    async with conn.cursor(row_factory=class_row(CarrierDates)) as cur:
        await cur.execute(
            """
            WITH e AS (
              SELECT s.shipment_id, s.received_at,
                     coalesce(r.occurred_at, s.occurred_at) AS occurred_at
              FROM shipment_event s
              LEFT JOIN shipment_event_reading r
                ON r.shipment_id = s.shipment_id
               AND r.carrier_event_id = s.carrier_event_id
               AND r.correction_number = (
                 SELECT max(l.correction_number) FROM shipment_event_reading l
                 WHERE l.shipment_id = s.shipment_id
                   AND l.carrier_event_id = s.carrier_event_id)
            )
            SELECT a.carrier, a.tracking_mode, count(*)::int AS events,
                   (count(*) FILTER (WHERE e.occurred_at > e.received_at))::int
                     AS dated_ahead,
                   max(e.occurred_at - e.received_at)
                     FILTER (WHERE e.occurred_at > e.received_at) AS furthest_ahead,
                   min(e.received_at - e.occurred_at)
                     FILTER (WHERE e.occurred_at <= e.received_at
                               AND e.received_at > %(since)s) AS shortest_delay
            FROM e
            JOIN shipment s ON s.id = e.shipment_id
            JOIN carrier_account a ON a.id = s.carrier_account_id
            GROUP BY a.id, a.carrier, a.tracking_mode
            HAVING a.tracking_mode IN ('push_fat', 'push_thin')
                OR max(e.occurred_at - e.received_at) > interval '0'
            ORDER BY a.carrier, a.id
            """,
            {"since": since},
        )
        return await cur.fetchall()


@dataclass(frozen=True, kw_only=True)
class UnmatchedLabel:
    """A tracking number a carrier sent events for that no label of ours has."""

    carrier: CarrierCode
    tracking_number: TrackingNumber
    extra_label: bool  # a resend made it, and we cancel it
    events: int
    first_received_at: datetime
    last_received_at: datetime


async def unmatched_labels(conn: Connection, limit: int) -> list[UnmatchedLabel]:
    """The unmatched events whose tracking number no labelled shipment has, as
    the match reads it (`mor.shipments.inbound`), by number: those we cannot
    explain first, then the extra labels we cancel, the newest first."""
    async with conn.cursor(row_factory=class_row(UnmatchedLabel)) as cur:
        await cur.execute(
            """
            SELECT a.carrier, u.tracking_number,
                   EXISTS (
                     SELECT 1 FROM carrier_request r
                     JOIN shipment s ON s.id = r.shipment_id
                     WHERE r.operation = 'cancel'
                       AND r.target_tracking_number = u.tracking_number
                       AND s.carrier_account_id = u.account_id) AS extra_label,
                   count(*)::int AS events,
                   min(i.received_at) AS first_received_at,
                   max(i.received_at) AS last_received_at
            FROM carrier_event_unmatched u
            JOIN carrier_inbox i ON i.id = u.inbox_id
            JOIN carrier_account a ON a.id = u.account_id
            WHERE NOT EXISTS (
              SELECT 1 FROM shipment s
              WHERE s.carrier_account_id = u.account_id
                AND s.tracking_number = u.tracking_number
                AND s.booking_state = 'labelled')
            GROUP BY u.account_id, a.carrier, u.tracking_number
            ORDER BY extra_label, last_received_at DESC, u.account_id,
                     u.tracking_number
            LIMIT %(limit)s
            """,
            {"limit": limit},
        )
        return await cur.fetchall()
