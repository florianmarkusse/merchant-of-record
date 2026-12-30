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
from mor.bank.port import BankProvider, BankSide
from mor.carrier_invoices.records import VarianceBearer, VarianceCause
from mor.carriers.port import ChargeGroup, Incoterm, ShipmentEventKind
from mor.carriers.records import (
    CarrierCancelMode,
    CarrierProvider,
    CarrierTrackingMode,
    PriceExpiry,
    PricePartKind,
    PriceState,
)
from mor.catalog.records import PriceReading, ProductState, SuggestionSource
from mor.checkout.records import AfterPayment, QuoteState, SessionState
from mor.disputes.records import DisputeAnswerOutcome, DisputeBearer, DisputeCause
from mor.duties.port import DutyProvider
from mor.duties.records import LookupState
from mor.hosts.records import HostFinding, HostState, HostUse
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
    UndeliverableOutcome,
)
from mor.merchants.records import (
    KeyEnv,
    KeyState,
    KybState,
    ReturnChoice,
    VendorAskSource,
)
from mor.messaging.facts import AggregateType, MessageType
from mor.messaging.guard import DuplicateGuard, VendorRequestState
from mor.messaging.routing import ConsumerName
from mor.money.currency import Currency
from mor.money.rounding import RoundingMode
from mor.order_copies.records import CopyOperation, LabelBooking, OrderCopyState
from mor.orders.records import ConfirmationState, OrderState
from mor.payments.records import PspOperation
from mor.payments.transitions import AttemptState
from mor.payouts.records import (
    ConversionState,
    FundingWait,
    PayoutDecision,
    PayoutMethod,
    PayoutState,
    ReserveUseReason,
    RunState,
    WithdrawnReason,
)
from mor.payouts.transfers import TransferState
from mor.people.records import MerchantAccessState
from mor.probe.records import ProbeState
from mor.provider_accounts import ProviderAccountKind
from mor.psp.port import (
    ActionKind,
    CaptureMode,
    DisputeEventKind,
    DisputeReason,
    DisputeStatus,
    InboundMode,
    LineType,
    PaymentMethod,
    PspEventKind,
    PspProvider,
    RefundEventKind,
    SettlementMode,
    StatusMode,
)
from mor.quote.groups import PartKind
from mor.quote.shipping import NotOfferedReason
from mor.rails.port import RailEventKind, RailProvider, RailStatusMode
from mor.refunds.records import RefundBearer, RefundReason, RefundState
from mor.returns.records import ReturnState
from mor.settlement.records import (
    ExceptionKind,
    LineState,
    ReadPhase,
    Reconciliation,
)
from mor.shipments.records import (
    BookingState,
    CancellationState,
    CarrierOperation,
    CorrectionAction,
    DocumentKind,
    PollingState,
    ShipmentFailure,
    ShipmentMilestone,
    TrackingStatus,
)
from mor.shops.records import (
    CatalogRunState,
    ConnectionState,
    CopyStock,
    RedactionEnd,
    ShopPlatform,
    SyncMode,
    TokenMode,
)
from mor.staff.records import StaffAccessState
from mor.storefront.records import StorefrontState


@dataclass(frozen=True)
class DatabaseEnum:
    name: str  # the PostgreSQL type's
    members: type[StrEnum]
    # Labels no code names any more: PostgreSQL cannot drop a value, and old
    # rows hold them. Reading one is refused (psycopg's DataError).
    retired: tuple[str, ...] = ()


# The echo flow's, retired by migration 0046.
ECHO_CONSUMERS = (
    "echo_send",
    "echo_inbox_decode",
    "echo_event_apply",
    "echo_tracking_start",
    "echo_poll",
    "echo_report_fetch",
)
ECHO_FACTS = (
    "echo_job_requested",
    "echo_job_echoed",
    "echo_job_refused",
    "echo_job_needs_person",
    "echo_inbox_stored",
    "echo_vendor_event_received",
    "echo_job_confirmed",
    "echo_job_archived",
    "echo_poll_due",
    "echo_events_wanted",
    "echo_report_due",
)

DATABASE_ENUMS: tuple[DatabaseEnum, ...] = (
    DatabaseEnum("account_kind", AccountKind),
    DatabaseEnum("actor_kind", ActorKind),
    DatabaseEnum("after_payment", AfterPayment),
    DatabaseEnum("aggregate_type", AggregateType, retired=("echo_account", "echo_job")),
    DatabaseEnum("api_key_env", KeyEnv),
    DatabaseEnum("api_key_state", KeyState),
    DatabaseEnum("card_fuel", CardFuel),
    DatabaseEnum("carrier_price_part", PricePartKind),
    DatabaseEnum("checkout_session_state", SessionState),
    DatabaseEnum("consumer_name", ConsumerName, retired=ECHO_CONSUMERS),
    DatabaseEnum("carrier_cancel_mode", CarrierCancelMode),
    DatabaseEnum("carrier_charge_group", ChargeGroup),
    DatabaseEnum("carrier_operation", CarrierOperation),
    DatabaseEnum("carrier_provider", CarrierProvider),
    DatabaseEnum("carrier_tracking_mode", CarrierTrackingMode),
    DatabaseEnum("currency", Currency),
    DatabaseEnum("dispute_answer_outcome", DisputeAnswerOutcome),
    DatabaseEnum("dispute_bearer", DisputeBearer),
    DatabaseEnum("dispute_cause", DisputeCause),
    DatabaseEnum("dispute_event_kind", DisputeEventKind),
    DatabaseEnum("dispute_reason", DisputeReason),
    DatabaseEnum("dispute_state", DisputeStatus),
    DatabaseEnum("duplicate_guard", DuplicateGuard),
    DatabaseEnum("duties_paid", DutiesPaid),
    DatabaseEnum("duty_lookup_state", LookupState),
    DatabaseEnum("duty_mode", DutyMode),
    DatabaseEnum("duty_provider", DutyProvider),
    DatabaseEnum("fee_component", FeeComponent),
    DatabaseEnum("fuel_applies", FuelApplies),
    DatabaseEnum("host_finding", HostFinding),
    DatabaseEnum("host_state", HostState),
    DatabaseEnum("host_use", HostUse),
    DatabaseEnum("incoterm", Incoterm),
    DatabaseEnum("invoice_section", InvoiceSection),
    DatabaseEnum("landed_band", Band),
    DatabaseEnum("landed_base", Base),
    DatabaseEnum("landed_basis", LandedBasis),
    DatabaseEnum("landed_charge", Charge),
    DatabaseEnum("landed_collector", Collector),
    DatabaseEnum("landed_limit_basis", LimitBasis),
    DatabaseEnum("market_group_kind", GroupKind),
    DatabaseEnum("market_status", MarketStatus),
    DatabaseEnum("merchant_access_state", MerchantAccessState),
    DatabaseEnum("staff_access_state", StaffAccessState),
    DatabaseEnum("merchant_kyb_state", KybState),
    DatabaseEnum("message_type", MessageType, retired=ECHO_FACTS),
    DatabaseEnum("not_offered_reason", NotOfferedReason),
    DatabaseEnum("order_confirmation_state", ConfirmationState),
    DatabaseEnum("copy_stock", CopyStock),
    DatabaseEnum("label_booking", LabelBooking),
    DatabaseEnum("order_copy_operation", CopyOperation),
    DatabaseEnum("order_copy_state", OrderCopyState),
    DatabaseEnum("order_state", OrderState),
    DatabaseEnum("payment_action_kind", ActionKind),
    DatabaseEnum("payment_attempt_state", AttemptState),
    DatabaseEnum("payment_method", PaymentMethod),
    DatabaseEnum("payout_method", PayoutMethod),
    DatabaseEnum("payout_run_state", RunState),
    DatabaseEnum("payout_conversion_state", ConversionState),
    DatabaseEnum("payout_decision", PayoutDecision),
    DatabaseEnum("payout_funding_wait", FundingWait),
    DatabaseEnum("payout_state", PayoutState),
    DatabaseEnum("payout_transfer_state", TransferState),
    DatabaseEnum("payout_withdrawn_reason", WithdrawnReason),
    DatabaseEnum("preference_condition", PreferenceCondition),
    DatabaseEnum("price_expiry", PriceExpiry),
    DatabaseEnum("price_source", PriceSource),
    DatabaseEnum("probe_state", ProbeState),
    DatabaseEnum("product_state", ProductState),
    DatabaseEnum("provider_account_kind", ProviderAccountKind),
    DatabaseEnum("psp_capture_mode", CaptureMode),
    DatabaseEnum("psp_event_kind", PspEventKind),
    DatabaseEnum("psp_inbound_mode", InboundMode),
    DatabaseEnum("psp_operation", PspOperation),
    DatabaseEnum("psp_provider", PspProvider),
    DatabaseEnum("bank_provider", BankProvider),
    DatabaseEnum("bank_side", BankSide),
    DatabaseEnum("rail_event_kind", RailEventKind),
    DatabaseEnum("rail_provider", RailProvider),
    DatabaseEnum("rail_status_mode", RailStatusMode),
    DatabaseEnum("psp_settlement_mode", SettlementMode),
    DatabaseEnum("psp_settlement_read_phase", ReadPhase),
    DatabaseEnum("psp_status_mode", StatusMode),
    DatabaseEnum("quote_part_kind", PartKind),
    DatabaseEnum("quote_state", QuoteState),
    DatabaseEnum("refund_bearer", RefundBearer),
    DatabaseEnum("refund_event_kind", RefundEventKind),
    DatabaseEnum("refund_reason", RefundReason),
    DatabaseEnum("refund_state", RefundState),
    DatabaseEnum("return_state", ReturnState),
    DatabaseEnum("reserve_use_reason", ReserveUseReason),
    DatabaseEnum("research_status", ResearchStatus),
    DatabaseEnum("restriction_rule", RestrictionRule),
    DatabaseEnum("return_choice", ReturnChoice),
    DatabaseEnum("rounding_mode", RoundingMode),
    DatabaseEnum("row_standing", Standing),
    DatabaseEnum("service_tier", ServiceTier),
    DatabaseEnum("undeliverable_outcome", UndeliverableOutcome),
    DatabaseEnum("settlement_exception_kind", ExceptionKind),
    DatabaseEnum("settlement_line_state", LineState),
    DatabaseEnum("settlement_line_type", LineType),
    DatabaseEnum("settlement_reconciliation", Reconciliation),
    DatabaseEnum("shipment_booking_state", BookingState),
    DatabaseEnum("shipment_cancellation_state", CancellationState),
    DatabaseEnum("shipment_correction_action", CorrectionAction),
    DatabaseEnum("shipment_document_kind", DocumentKind),
    DatabaseEnum("shipment_event_kind", ShipmentEventKind),
    DatabaseEnum("shipment_failure", ShipmentFailure),
    DatabaseEnum("shipment_milestone_kind", ShipmentMilestone),
    DatabaseEnum("shipment_polling_state", PollingState),
    DatabaseEnum("shipment_tracking_status", TrackingStatus),
    DatabaseEnum("shipping_price_state", PriceState),
    DatabaseEnum("catalog_run_state", CatalogRunState),
    DatabaseEnum("shop_connection_state", ConnectionState),
    DatabaseEnum("storefront_state", StorefrontState),
    DatabaseEnum("price_reading", PriceReading),
    DatabaseEnum("shop_platform", ShopPlatform),
    DatabaseEnum("shop_redaction_end", RedactionEnd),
    DatabaseEnum("shop_sync_mode", SyncMode),
    DatabaseEnum("shop_token_mode", TokenMode),
    DatabaseEnum("suggestion_source", SuggestionSource),
    DatabaseEnum("surcharge_basis", SurchargeBasis),
    DatabaseEnum("surcharge_trigger", SurchargeTrigger),
    DatabaseEnum("variance_bearer", VarianceBearer),
    DatabaseEnum("variance_cause", VarianceCause),
    DatabaseEnum("vendor_request_state", VendorRequestState),
    DatabaseEnum("vendor_ask_source", VendorAskSource),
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
    for enum in DATABASE_ENUMS:
        by_name[enum.name] = enum.members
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
