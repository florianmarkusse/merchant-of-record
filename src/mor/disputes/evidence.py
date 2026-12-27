"""What we know of a disputed payment, as a first draft of our evidence
(docs/design-disputes.md §4): the invoice, the parcel and its way, the delivery address,
and what was refunded already. A person reads it, changes it and sends it.
"""

import uuid
from datetime import datetime

from conventions_core.dates import nato_minute
from postgresql_kit.rows import maybe_value

from mor.checkout.addresses import Address
from mor.checkout.sessions import read_address
from mor.db.connect import Connection
from mor.disputes.resuming import disputed_order
from mor.disputes.store import Dispute
from mor.ids import CheckoutAddressId
from mor.invoices.store import invoice_for_order
from mor.money.amount import format_major
from mor.psp.port import DisputeEvidence
from mor.refunds.records import RefundState
from mor.refunds.review import OrderRefund, refunds_of_order
from mor.shipments.records import (
    ReachedMilestone,
    ShipmentMilestone,
    TrackingStatus,
)
from mor.shipments.store import order_shipment, reached_milestones


def _address_line(address: Address) -> str:
    parts: list[str] = []
    for part in (
        address.name,
        address.line1,
        address.line2,
        address.city,
        address.region,
        address.postcode,
        str(address.country),
    ):
        if part:
            parts.append(part)
    return ", ".join(parts)


def _way(reached: list[ReachedMilestone]) -> list[str]:
    said: list[str] = []
    for each in reached:
        words = each.milestone.value.replace("_", " ")
        said.append(f"- {nato_minute(each.occurred_at)}: {words}")
    return said


def _refunded(refunds: list[OrderRefund]) -> list[str]:
    said: list[str] = []
    for refund in refunds:
        amount = f"{format_major(refund.amount)} {refund.amount.currency}"
        asked = nato_minute(refund.requested_at)
        match refund.state:
            case RefundState.SUCCEEDED:
                said.append(f"We refunded {amount} to the buyer, asked for on {asked}.")
            case RefundState.REQUESTED | RefundState.PENDING:
                said.append(
                    f"A refund of {amount} to the buyer is on its way since {asked}."
                )
            case RefundState.FAILED | RefundState.NEEDS_PERSON:
                pass  # not one the buyer's bank can see
    return said


def _delivered_at(
    tracking: TrackingStatus, reached: list[ReachedMilestone]
) -> datetime | None:
    """Of the delivery that stands."""
    if tracking != TrackingStatus.DELIVERED:
        return None
    for each in reversed(reached):
        if each.milestone == ShipmentMilestone.DELIVERED:
            return each.occurred_at
    return None


async def draft_evidence(conn: Connection, dispute: Dispute) -> DisputeEvidence:
    """Empty for a second capture, which made no order."""
    order_id = await disputed_order(conn, dispute.attempt_id)
    if order_id is None:
        return DisputeEvidence(
            explanation="",
            invoice_number=None,
            carrier_name=None,
            tracking_number=None,
            delivered_at=None,
            delivery_address=None,
        )
    said: list[str] = []
    issued = await invoice_for_order(conn, order_id)
    address_id = await maybe_value(
        conn,
        "SELECT address_id FROM order_ WHERE id = %(order)s",
        {"order": order_id},
        uuid.UUID,
    )
    assert address_id is not None, order_id  # the column is never null
    address = await read_address(conn, CheckoutAddressId(address_id))
    assert address is not None, order_id  # its foreign key
    shipment = await order_shipment(conn, order_id)
    reached: list[ReachedMilestone] = []
    if shipment is not None:
        reached = await reached_milestones(conn, shipment.id)
    if reached:
        said.append("What the carrier reported of the parcel:")
        said.extend(_way(reached))
    said.extend(_refunded(await refunds_of_order(conn, order_id)))
    sent = shipment is not None and shipment.tracking_number is not None
    return DisputeEvidence(
        explanation="\n".join(said),
        invoice_number=None if issued is None else issued.number_text,
        carrier_name=(
            str(shipment.carrier).replace("_", " ")
            if shipment is not None and sent
            else None
        ),
        tracking_number=None if shipment is None else shipment.tracking_number,
        delivered_at=(
            None
            if shipment is None
            else _delivered_at(shipment.tracking_status, reached)
        ),
        delivery_address=_address_line(address),
    )
