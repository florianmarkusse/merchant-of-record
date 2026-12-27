"""What the shipment fuzzer and the concurrent shipment runs check about
labels (docs/design-shipments.md §9), per carrier account, against what the
fake carrier holds.

A carrier that keeps keys, or none, never holds two labels for one
shipment; only a `compensable` one may hold extras, and only while the
shipment is booking or sorting them out; a labelled shipment's label is
live at the carrier, with both documents stored; a failed or stuck one has
no live label. One being cancelled keeps its documents, and once cancelled has no
live label (tests/flow/cancel_checks.py has the rest).
"""

from dataclasses import dataclass

from psycopg.rows import class_row

from mor.db.connect import Connection
from mor.ids import CarrierAccountId, ShipmentId
from mor.messaging.guard import DuplicateGuard


@dataclass(frozen=True, kw_only=True)
class LabelCount:
    """One shipment beside what the fake carrier holds for it."""

    id: ShipmentId
    booking_state: str
    tracking_number: str | None
    labels: int
    live: int
    ours_live: int  # live labels with our tracking number: 0 or 1
    documents: int
    refused: bool  # its receiver's address, by the carrier


async def label_counts(
    conn: Connection, account_id: CarrierAccountId
) -> list[LabelCount]:
    """The shipments booked on one carrier account. An extra label carries
    our reference too, so the fake's labels are found by it."""
    async with conn.cursor(row_factory=class_row(LabelCount)) as cur:
        await cur.execute(
            """
            SELECT s.id, s.booking_state::text AS booking_state,
                   s.tracking_number,
                   count(c.tracking_number)::int AS labels,
                   (count(c.tracking_number)
                     FILTER (WHERE c.state = 'live'))::int AS live,
                   (count(c.tracking_number)
                     FILTER (WHERE c.state = 'live'
                             AND c.tracking_number = s.tracking_number))::int
                     AS ours_live,
                   (SELECT count(*) FROM shipment_document d
                    WHERE d.shipment_id = s.id)::int AS documents,
                   coalesce(
                     (SELECT a.line1 LIKE 'REFUSE%%' FROM checkout_address a
                      WHERE a.id = s.receiver_address_id),
                     (SELECT h.line1 LIKE 'REFUSE%%' FROM merchant_return_choice h
                      WHERE h.id = s.receiver_choice_id)) AS refused
            FROM shipment s
            LEFT JOIN fake_vendor.carrier_shipment c ON c.reference = s.id::text
            WHERE s.carrier_account_id = %(account_id)s
            GROUP BY s.id ORDER BY s.id
            """,
            {"account_id": account_id},
        )
        return await cur.fetchall()


async def check_labels(
    conn: Connection, account_id: CarrierAccountId, guard: DuplicateGuard
) -> None:
    for shipment in await label_counts(conn, account_id):
        match guard:
            case DuplicateGuard.VENDOR_CONSTRAINT | DuplicateGuard.NONE:
                # Its key replays a booking, or it is never sent again
                # unless a person saw no label: never a second label.
                assert shipment.labels <= 1, shipment
            case DuplicateGuard.COMPENSABLE:
                if shipment.booking_state not in ("booking", "deduplicating"):
                    assert shipment.live <= 1, shipment
        match shipment.booking_state:
            case "labelled":
                assert shipment.ours_live == 1, shipment
                assert shipment.documents == 2, shipment
            case "label_failed" | "needs_person":
                assert shipment.live == 0, shipment
                assert shipment.documents == 0, shipment
            case "cancelling":
                assert shipment.documents == 2, shipment
                assert shipment.live == shipment.ours_live, shipment
            case "cancelled":
                assert shipment.live == 0, shipment
                had_one = shipment.tracking_number is not None
                assert shipment.documents == (2 if had_one else 0), shipment
            case _:
                assert shipment.documents == 0, shipment


async def check_every_booking_ended(
    conn: Connection, account_id: CarrierAccountId
) -> int:
    """Drained, every stuck one booked again or answered: labelled with one live
    label, or cancelled, unless its address was refused: that alone fails for good.
    How many shipments there are."""
    counts = await label_counts(conn, account_id)
    for shipment in counts:
        match shipment.booking_state:
            case "labelled":
                assert shipment.live == 1 and not shipment.refused, shipment
            case "label_failed":
                assert shipment.refused, shipment
            case "cancelled":
                pass
            case _:
                raise AssertionError(f"left {shipment.booking_state}: {shipment}")
    return len(counts)
