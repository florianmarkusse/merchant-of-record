"""Shipment closed sets and records apart from the flow, so `mor.db.enums`
and the facts can load them (the flow imports the database).
docs/design-shipments.md §5."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import NewType

from mor.audit import Actor
from mor.carriers.port import Incoterm, ShipmentEventKind
from mor.carriers.records import Parcel
from mor.ids import (
    CarrierAccountId,
    CarrierCode,
    CarrierEventId,
    CheckoutAddressId,
    CorrectionNumber,
    ExportDeclarationNo,
    MarketLoadId,
    MerchantShipFromId,
    OrderId,
    ServiceCode,
    ShipmentId,
    TrackingNumber,
)


class BookingState(StrEnum):
    """Matches `shipment_booking_state`: the machine we drive."""

    BOOKING = "booking"  # asked of the carrier, no label recorded yet
    LABELLED = "labelled"  # one label, its documents stored
    DEDUPLICATING = "deduplicating"  # a resend may have made extra labels
    LABEL_FAILED = "label_failed"  # refused, by the carrier or before asking
    NEEDS_PERSON = "needs_person"  # no answer on `none`, and none found


class TrackingStatus(StrEnum):
    """Matches `shipment_tracking_status`: derived from the carrier's
    events (`mor.shipments.tracking`), `none` until the first."""

    NONE = "none"
    PICKED_UP = "picked_up"
    IN_TRANSIT = "in_transit"
    HELD_AT_CUSTOMS = "held_at_customs"
    DELIVERED = "delivered"
    RETURNING = "returning"
    RETURNED = "returned"
    LOST = "lost"


class PollingState(StrEnum):
    """Matches `shipment_polling_state`: whether we fetch the shipment's
    events on a schedule (`mor.shipments.polling`)."""

    NOT_POLLED = "not_polled"  # no label yet, or its carrier pushes
    POLLING = "polling"  # the poll of `poll_number` is due, now or later
    OVER = "over"  # nothing the carrier may still say changes anything
    STOPPED = "stopped"  # no news for long: a person looks into it


class ShipmentMilestone(StrEnum):
    """Matches `shipment_milestone_kind`: what a change of the tracking status
    may reach (`mor.shipments.tracking.milestones_reached`)."""

    PICKED_UP = "picked_up"
    HELD_AT_CUSTOMS = "held_at_customs"
    DELIVERED = "delivered"
    DELIVERY_WITHDRAWN = "delivery_withdrawn"
    RETURNING = "returning"
    RETURNED = "returned"
    LOST = "lost"
    RETURN_WITHDRAWN = "return_withdrawn"  # by a correction only


class ShipmentFailure(StrEnum):
    """Matches `shipment_failure`: why a shipment is `label_failed`."""

    SHIP_FROM_ELSEWHERE = "ship_from_elsewhere"  # not the service's origin
    NO_CARRIER_ACCOUNT = "no_carrier_account"
    ADDRESS_REFUSED = "address_refused"
    CUSTOMS_REFUSED = "customs_refused"
    REFUSED = "refused"


class CorrectionAction(StrEnum):
    """Matches `shipment_correction_action`."""

    STATE = "state"
    DISREGARD = "disregard"
    COUNT_AGAIN = "count_again"
    RULE_RUN = "rule_run"  # by a changed rule, not about one event


class CarrierOperation(StrEnum):
    """Matches `carrier_operation`."""

    BOOK = "book"
    CANCEL = "cancel"


class DocumentKind(StrEnum):
    """Matches `shipment_document_kind`."""

    LABEL = "label"
    COMMERCIAL_INVOICE = "commercial_invoice"


# The outbound parcel; returns (slice 8) take the next numbers.
OUTBOUND = 0


@dataclass(frozen=True, kw_only=True)
class Shipment:
    id: ShipmentId
    order_id: OrderId
    sequence: int
    carrier: CarrierCode
    carrier_account_id: CarrierAccountId | None  # none: no account yet
    service: ServiceCode
    market_load_id: MarketLoadId
    parcel: Parcel
    ship_from_id: MerchantShipFromId
    receiver_address_id: CheckoutAddressId
    incoterm: Incoterm
    booking_state: BookingState
    failure: ShipmentFailure | None
    detail: str | None
    tracking_status: TrackingStatus
    return_window_ends_at: datetime | None  # none: no delivery stands
    polling_state: PollingState
    polling_since: datetime | None  # when polling started, or started again
    poll_number: int  # the last poll scheduled
    tracking_number: TrackingNumber | None
    export_declaration_no: ExportDeclarationNo | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, kw_only=True)
class ShipmentEvent:
    """What a carrier said happened to the parcel, as last read from its bytes."""

    carrier_event_id: CarrierEventId
    kind: ShipmentEventKind
    occurred_at: datetime  # as the carrier dates it
    received_at: datetime  # when the bytes that brought it reached us


@dataclass(frozen=True, kw_only=True)
class ReachedMilestone:
    """One time the shipment's status entered a milestone, as a page shows it."""

    milestone: ShipmentMilestone
    number: int
    occurred_at: datetime  # its event's date, never after we received it
    correction_number: (
        CorrectionNumber | None
    )  # none: a carrier's event brought it there


@dataclass(frozen=True, kw_only=True)
class StatedEvent:
    """What a person said happened to the parcel."""

    number: CorrectionNumber  # its correction's
    kind: ShipmentEventKind
    occurred_at: datetime
    received_at: datetime  # when it was stated


type EventInForce = ShipmentEvent | StatedEvent


@dataclass(frozen=True)
class CarrierTarget:
    carrier_event_id: CarrierEventId


@dataclass(frozen=True)
class StatedTarget:
    number: CorrectionNumber  # of the one that stated it


type Target = CarrierTarget | StatedTarget


@dataclass(frozen=True)
class State:
    kind: ShipmentEventKind
    occurred_at: datetime


@dataclass(frozen=True)
class Disregard:
    target: Target


@dataclass(frozen=True)
class CountAgain:
    target: Target


# What a person may do to a shipment's events (docs/design-shipments.md §7).
type Change = State | Disregard | CountAgain


@dataclass(frozen=True)
class RuleRun:
    """A changed rule run again over the shipment's events: what it read
    otherwise is in `shipment_event_reading` (mor.shipments.rule_run)."""


@dataclass(frozen=True, kw_only=True)
class Reading:
    """An event of the carrier's, read otherwise than before."""

    carrier_event_id: CarrierEventId
    kind: ShipmentEventKind
    occurred_at: datetime


@dataclass(frozen=True, kw_only=True)
class Correction:
    number: CorrectionNumber
    change: Change | RuleRun
    reason: str
    actor: Actor
    created_at: datetime


# A row read under its row lock (`SELECT … FOR UPDATE`), made only by
# the lock function: the functions that change the row take this type, so
# pyright refuses a read-then-write on a row read without its lock
# (docs/design-messaging.md §5). It says the row was locked when
# read, not that the transaction holding the lock is still open.
LockedShipment = NewType("LockedShipment", Shipment)
