"""Database enums read straight into our StrEnums.

Every connection registers psycopg's enum loader for each pair below, so a
column of that type comes back as the StrEnum member, not as text, and a
row can be read into its domain record with `class_row` directly. A member
is sent as the database type, so a member of the wrong enum is refused by
PostgreSQL instead of stored as text.

psycopg matches members to labels by member name (`CARD`); ours match by
value (`card`), so each registration passes the mapping by value.

Every database enum is listed (`tests/db/test_enums.py`). A StrEnum
listed here lives in a module that does not import the
database (a flow module's states go in its `records`).

This module may not import `mor.db.connect`, which imports it: it names
the connection type itself.
"""

from dataclasses import dataclass
from enum import StrEnum

import psycopg
from postgresql_kit.rows import fetch_all
from psycopg.rows import TupleRow
from psycopg.types.enum import EnumInfo, register_enum

from mor.audit import ActorKind
from mor.bank.port import BankProvider
from mor.carriers.port import Incoterm
from mor.carriers.records import (
    CarrierProvider,
    CarrierTrackingMode,
    PriceExpiry,
    PricePartKind,
    PriceState,
)
from mor.checkout.records import AfterPayment, QuoteState, SessionState
from mor.duties.port import DutyProvider
from mor.duties.records import LookupState
from mor.echo.events import VendorStatus
from mor.echo.port import EchoProvider, EventKind, EventMode
from mor.echo.records import EchoEventSource, EchoJobState, EchoOperation
from mor.invoices.records import InvoiceSection
from mor.ledger.account import AccountKind
from mor.markets.records import (
    Band,
    Base,
    CardFuel,
    Charge,
    Collector,
    DutiesPaid,
    DutyMode,
    FeeComponent,
    FuelApplies,
    GroupKind,
    LandedBasis,
    LimitBasis,
    MarketStatus,
    PreferenceCondition,
    PriceSource,
    ResearchStatus,
    RestrictionRule,
    ServiceTier,
    Standing,
    SurchargeBasis,
    SurchargeTrigger,
)
from mor.merchants.records import KeyEnv, KeyState, KybState
from mor.messaging.facts import AggregateType, MessageType
from mor.messaging.guard import DuplicateGuard, VendorRequestState
from mor.messaging.routing import ConsumerName
from mor.money.currency import Currency
from mor.money.rounding import RoundingMode
from mor.orders.records import OrderState
from mor.payments.records import PspOperation
from mor.payments.transitions import AttemptState
from mor.probe.records import ProbeState
from mor.provider_accounts import ProviderAccountKind
from mor.psp.port import (
    ActionKind,
    CaptureMode,
    InboundMode,
    LineType,
    PaymentMethod,
    PspEventKind,
    PspProvider,
    SettlementMode,
    StatusMode,
)
from mor.quote.groups import PartKind
from mor.quote.shipping import NotOfferedReason
from mor.settlement.records import (
    ExceptionKind,
    LineState,
    ReadPhase,
    Reconciliation,
)
from mor.shipments.records import (
    BookingState,
    CarrierOperation,
    DocumentKind,
    ShipmentFailure,
    TrackingStatus,
)


DATABASE_ENUMS: tuple[tuple[str, type[StrEnum]], ...] = (
    ("account_kind", AccountKind),
    ("actor_kind", ActorKind),
    ("after_payment", AfterPayment),
    ("aggregate_type", AggregateType),
    ("api_key_env", KeyEnv),
    ("api_key_state", KeyState),
    ("card_fuel", CardFuel),
    ("carrier_price_part", PricePartKind),
    ("checkout_session_state", SessionState),
    ("consumer_name", ConsumerName),
    ("carrier_operation", CarrierOperation),
    ("carrier_provider", CarrierProvider),
    ("carrier_tracking_mode", CarrierTrackingMode),
    ("currency", Currency),
    ("duplicate_guard", DuplicateGuard),
    ("duties_paid", DutiesPaid),
    ("duty_lookup_state", LookupState),
    ("duty_mode", DutyMode),
    ("duty_provider", DutyProvider),
    ("echo_event_kind", EventKind),
    ("echo_event_mode", EventMode),
    ("echo_event_source", EchoEventSource),
    ("echo_job_state", EchoJobState),
    ("echo_operation", EchoOperation),
    ("echo_provider", EchoProvider),
    ("echo_vendor_status", VendorStatus),
    ("fee_component", FeeComponent),
    ("fuel_applies", FuelApplies),
    ("incoterm", Incoterm),
    ("invoice_section", InvoiceSection),
    ("landed_band", Band),
    ("landed_base", Base),
    ("landed_basis", LandedBasis),
    ("landed_charge", Charge),
    ("landed_collector", Collector),
    ("landed_limit_basis", LimitBasis),
    ("market_group_kind", GroupKind),
    ("market_status", MarketStatus),
    ("merchant_kyb_state", KybState),
    ("message_type", MessageType),
    ("not_offered_reason", NotOfferedReason),
    ("order_state", OrderState),
    ("payment_action_kind", ActionKind),
    ("payment_attempt_state", AttemptState),
    ("payment_method", PaymentMethod),
    ("preference_condition", PreferenceCondition),
    ("price_expiry", PriceExpiry),
    ("price_source", PriceSource),
    ("probe_state", ProbeState),
    ("provider_account_kind", ProviderAccountKind),
    ("psp_capture_mode", CaptureMode),
    ("psp_event_kind", PspEventKind),
    ("psp_inbound_mode", InboundMode),
    ("psp_operation", PspOperation),
    ("psp_provider", PspProvider),
    ("bank_provider", BankProvider),
    ("psp_settlement_mode", SettlementMode),
    ("psp_settlement_read_phase", ReadPhase),
    ("psp_status_mode", StatusMode),
    ("quote_part_kind", PartKind),
    ("quote_state", QuoteState),
    ("research_status", ResearchStatus),
    ("restriction_rule", RestrictionRule),
    ("rounding_mode", RoundingMode),
    ("row_standing", Standing),
    ("service_tier", ServiceTier),
    ("settlement_exception_kind", ExceptionKind),
    ("settlement_line_state", LineState),
    ("settlement_line_type", LineType),
    ("settlement_reconciliation", Reconciliation),
    ("shipment_booking_state", BookingState),
    ("shipment_document_kind", DocumentKind),
    ("shipment_failure", ShipmentFailure),
    ("shipment_tracking_status", TrackingStatus),
    ("shipping_price_state", PriceState),
    ("surcharge_basis", SurchargeBasis),
    ("surcharge_trigger", SurchargeTrigger),
    ("vendor_request_state", VendorRequestState),
)


@dataclass(frozen=True, kw_only=True)
class _EnumType:
    typname: str
    oid: int
    typarray: int
    labels: list[str]


async def register_enums(conn: psycopg.AsyncConnection[TupleRow]) -> None:
    """Register every listed enum the database has, in one query. One it
    lacks yet (a database before its migration, as the migration runner
    meets it) is skipped: its column cannot be read either."""
    by_name: dict[str, type[StrEnum]] = {}
    for name, enum in DATABASE_ENUMS:
        by_name[name] = enum
    found = await fetch_all(
        conn,
        """
        SELECT t.typname, t.oid, t.typarray,
               array_agg(e.enumlabel ORDER BY e.enumsortorder) AS labels
        FROM pg_type t
        JOIN pg_namespace n ON n.oid = t.typnamespace
        JOIN pg_enum e ON e.enumtypid = t.oid
        WHERE n.nspname = 'public' AND t.typname = ANY(%(names)s)
        GROUP BY t.typname, t.oid, t.typarray
        ORDER BY t.typname
        """,
        {"names": list(by_name)},
        _EnumType,
    )
    for enum_type in found:
        enum = by_name[enum_type.typname]
        mapping: dict[StrEnum, str] = {}
        for member in enum:
            mapping[member] = member.value
        register_enum(
            EnumInfo(
                enum_type.typname, enum_type.oid, enum_type.typarray, enum_type.labels
            ),
            conn,
            enum,
            mapping=mapping,
        )
