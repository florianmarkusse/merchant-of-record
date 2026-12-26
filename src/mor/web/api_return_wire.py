"""A return as the merchant API shows it (docs/design-refunds.md §9): in the order, in
the list of them, and as the answer to a decision."""

import msgspec
from conventions_core.dates import rfc3339_seconds

from mor.ids import (
    CarrierCode,
    PublicOrderId,
    PublicRefundId,
    PublicReturnId,
    PublicShipmentId,
    TrackingNumber,
)
from mor.public_ids import (
    order_public_id,
    refund_public_id,
    return_public_id,
    shipment_public_id,
)
from mor.returns.records import ReturnReason, ReturnState
from mor.returns.review import ReturnParcel, ReturnSeen
from mor.shipments.records import BookingState, TrackingStatus


class ReturnLineOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    line: int  # of the order's lines, 0 first
    quantity: int


class ReturnParcelOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """The goods on their way to the return address."""

    id: PublicShipmentId
    booking: BookingState
    tracking: TrackingStatus
    carrier: CarrierCode
    tracking_number: TrackingNumber | None


class ReturnOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    id: PublicReturnId
    object: str
    order_id: PublicOrderId
    number: int  # of the order's returns, from 1
    reason: ReturnReason
    explanation: str  # the buyer's words; empty where a withdrawal has none
    state: ReturnState
    lines: list[ReturnLineOut]
    goes_back: bool  # by the merchant's setting; else the buyer keeps the goods
    requested_at: str
    answer_by: str | None  # while `requested`: from then on, we decide it
    send_by: str | None  # once it has its label: not sent by then, it closes
    rejected_because: str | None
    parcel: ReturnParcelOut | None
    refund_id: PublicRefundId | None  # once the buyer is refunded for it


class ReturnListIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The query of the list."""

    state: ReturnState | None = None
    starting_after: str = ""


class ReturnListOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    object: str
    data: list[ReturnOut]
    has_more: bool  # ask again with `starting_after` the last one's id


def _parcel_shown(parcel: ReturnParcel) -> ReturnParcelOut:
    return ReturnParcelOut(
        id=shipment_public_id(parcel.id),
        booking=parcel.booking,
        tracking=parcel.tracking,
        carrier=parcel.carrier,
        tracking_number=parcel.tracking_number,
    )


def return_shown(seen: ReturnSeen) -> ReturnOut:
    lines: list[ReturnLineOut] = []
    for units in seen.units:
        lines.append(ReturnLineOut(units.line, units.quantity))
    answer_by: str | None = None
    if seen.state == ReturnState.REQUESTED:
        assert seen.answer_due_at is not None, seen.id  # only a claim is `requested`
        answer_by = rfc3339_seconds(seen.answer_due_at)
    return ReturnOut(
        id=return_public_id(seen.id),
        object="return",
        order_id=order_public_id(seen.order_id),
        number=seen.number,
        reason=seen.reason,
        explanation=seen.explanation,
        state=seen.state,
        lines=lines,
        goes_back=seen.goes_back,
        requested_at=rfc3339_seconds(seen.requested_at),
        answer_by=answer_by,
        send_by=None if seen.closes_at is None else rfc3339_seconds(seen.closes_at),
        rejected_because=seen.rejected_because,
        parcel=None if seen.parcel is None else _parcel_shown(seen.parcel),
        refund_id=None if seen.refund_id is None else refund_public_id(seen.refund_id),
    )


def return_out(seen: ReturnSeen) -> bytes:
    return msgspec.json.encode(return_shown(seen))


def return_list_out(returns: list[ReturnSeen], has_more: bool) -> bytes:
    data: list[ReturnOut] = []
    for seen in returns:
        data.append(return_shown(seen))
    return msgspec.json.encode(
        ReturnListOut(object="list", data=data, has_more=has_more)
    )
