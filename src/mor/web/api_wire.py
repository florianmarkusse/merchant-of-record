"""The merchant API's wire format (design-merchant-surfaces §4;
docs/design-quote.md §5, 4d-1): what is decoded at the edge, what is sent
back, and the one error shape.

Every body is decoded by msgspec into a frozen record with its limits
(`Meta`) before anything else sees it. Unknown fields are refused, so a
field v1 does not take (`tax_behavior`) is an error, not ignored.
"""

import hashlib
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal

import msgspec
from conventions_core.dates import rfc3339_seconds
from msgspec import Meta
from starlette.responses import Response

from mor.carriers.records import Parcel
from mor.checkout.addresses import Address
from mor.checkout.quotes import MadeQuote, RefusedQuote, StoredQuote
from mor.checkout.records import (
    OFFERED_CATEGORIES,
    AfterPayment,
    CheckoutSession,
    Customs,
    QuoteState,
    SessionDraft,
    SessionState,
    SoldLine,
)
from mor.disputes.answers import AnswerBlocker
from mor.disputes.review import MerchantDispute
from mor.ids import (
    CarrierCode,
    CountryCode,
    GoodsCategory,
    HsCode,
    MerchantSku,
    OrderId,
    PublicMerchantId,
    PublicOrderId,
    PublicQuoteId,
    PublicRefundId,
    PublicSessionId,
    PublicShipmentId,
    ServiceCode,
    TrackingNumber,
)
from mor.markets.records import MarketSet
from mor.merchants.classifications import SkuClassification
from mor.merchants.records import KybState, Merchant
from mor.money.amount import Money
from mor.money.currency import Currency, currency_of
from mor.orders.confirmations import Confirmation
from mor.orders.records import ConfirmationState, OrderState
from mor.orders.store import Order
from mor.public_ids import (
    merchant_public_id,
    order_public_id,
    quote_public_id,
    refund_public_id,
    session_public_id,
    shipment_public_id,
)
from mor.refunds.records import OrderRefundReason, RefundReason, RefundState
from mor.refunds.requests import NotRefundable, RefundUnits
from mor.refunds.review import OrderRefund
from mor.returns.requests import ClaimNotDecided
from mor.returns.review import ReturnSeen
from mor.shipments.records import (
    BookingState,
    Cancellation,
    CancellationState,
    ReachedMilestone,
    Shipment,
    ShipmentMilestone,
    TrackingStatus,
)
from mor.web.api_dispute_wire import DisputeOut, dispute_shown
from mor.web.api_money_wire import MoneyOut, money_out
from mor.web.api_return_wire import ReturnOut, return_shown


# --- what comes in -----------------------------------------------------------------

# No NUL in any of these, which PostgreSQL stores in no text.
type Text = Annotated[str, Meta(pattern=r"^[^\x00]+$", max_length=500)]
type Reference = Annotated[str, Meta(pattern=r"^[^\x00]+$", max_length=200)]
type Country = Annotated[CountryCode, Meta(pattern="^[A-Z]{2}$")]
type Url = Annotated[str, Meta(pattern=r"^https?://[^\x00]*$", max_length=2000)]


class MoneyIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    amount_minor: Annotated[int, Meta(ge=0, le=10**15)]
    currency: Annotated[str, Meta(pattern="^[A-Z]{3}$")]


class CustomsIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    description: Text
    origin_country: Country
    weight_g: Annotated[int, Meta(ge=1, le=1_000_000)]  # one unit's
    hs_code: Annotated[HsCode, Meta(pattern="^[0-9]{4,10}$")] | None = None


class LineIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    name: Text
    quantity: Annotated[int, Meta(ge=1, le=10_000)]
    unit_price: MoneyIn
    category: Annotated[str, Meta(pattern=r"^[^\x00]+$", max_length=100)]
    customs: CustomsIn
    # Required: we classify per SKU (docs/design-shipments.md §4).
    merchant_sku: Annotated[MerchantSku, Meta(pattern=r"^[^\x00]+$", max_length=200)]


class ParcelIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    weight_g: Annotated[int, Meta(ge=1, le=1_000_000)]
    length_mm: Annotated[int, Meta(ge=1, le=10_000)]
    width_mm: Annotated[int, Meta(ge=1, le=10_000)]
    height_mm: Annotated[int, Meta(ge=1, le=10_000)]


type Lines = Annotated[list[LineIn], Meta(min_length=1, max_length=100)]


class SessionIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    lines: Lines
    parcel: ParcelIn
    return_url: Url
    cancel_url: Url
    merchant_reference: Reference | None = None
    # Where the buyer lands once paid (docs/design-payments.md §6).
    after_payment: Literal["our_page", "merchant_page"] = "our_page"


class EstimateIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    lines: Lines
    parcel: ParcelIn
    country: Country


class RefundLineIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    line: Annotated[int, Meta(ge=0, le=99)]  # of the order's lines, 0 first
    quantity: Annotated[int, Meta(ge=1, le=10_000)]


# What a merchant may say. The other reasons are not its to give: a cancelled order
# has its label cancelled first, and a lost or undeliverable parcel is for our staff
# to confirm, as we may bear it (docs/design-refunds.md §4, §7, §8).
type MerchantRefundReason = Literal["withdrawal", "defective", "not_as_described"]


class RefundIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    order_id: Annotated[PublicOrderId, Meta(max_length=100)]
    reason: MerchantRefundReason
    lines: Annotated[list[RefundLineIn], Meta(min_length=1, max_length=100)]


class ApproveIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Approving takes no field: a request without a body is this one."""


class RejectIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """`reason` is what the buyer reads. A word of it at least, and no NUL, which
    PostgreSQL stores in no text."""

    reason: Annotated[
        str, Meta(pattern=r"^[^\x00]*[^\s\x00][^\x00]*$", max_length=2000)
    ]


# --- errors ------------------------------------------------------------------------


class ErrorType(StrEnum):
    INVALID_REQUEST = "invalid_request"
    AUTHENTICATION = "authentication"
    IDEMPOTENCY = "idempotency"
    NOT_FOUND = "not_found"
    QUOTE_REFUSED = "quote_refused"
    PENDING = "pending"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"  # on our side: no market data, no pricing


type ErrorCode = Literal[
    "invalid_body",
    "invalid_field",
    "idempotency_key_missing",
    "order_not_ready",
    "order_not_confirmed",
    "too_late_to_cancel",
    "currency_not_supported",
    "unknown_category",
    "category_not_offered",
    "ship_from_missing",
    "authentication_failed",
    "idempotency_key_reused",
    "not_found",
    "country_not_supported",
    "country_closed",
    "classification_needed",
    "duty_rate_unavailable",
    "no_service_for_lane",
    "estimate_pending",
    "rate_limited",
    "no_market_data",
    "pricing_unavailable",
    "unknown_line",
    "more_than_left",
    "partial_refund_not_supported",
    "order_disputed",
    "refunded_by_dispute",
    "nothing_to_refund",
    "return_decided",
    "answer_time_over",
    "refunded_already",
    "dispute_answered",
    "dispute_over",
]


@dataclass(frozen=True, kw_only=True)
class ApiError:
    status: int
    type: ErrorType
    code: ErrorCode
    message: str
    param: str | None = None
    retry_after_s: int | None = None


class _ErrorBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    type: ErrorType
    code: ErrorCode
    message: str
    param: str | None


class _ErrorOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    error: _ErrorBody


def error_response(error: ApiError) -> Response:
    body = _ErrorOut(
        _ErrorBody(
            type=error.type,
            code=error.code,
            message=error.message,
            param=error.param,
        )
    )
    headers: dict[str, str] = {}
    if error.retry_after_s is not None:
        headers["Retry-After"] = str(error.retry_after_s)
    return Response(
        msgspec.json.encode(body),
        status_code=error.status,
        media_type="application/json",
        headers=headers,
    )


def json_response(status: int, body: bytes) -> Response:
    return Response(body, status_code=status, media_type="application/json")


# msgspec names the field in its message: "… - at `$.lines[0].quantity`".
_AT = re.compile(r" - at `\$\.?(.*)`$")


def decode[T](body: bytes, record: type[T]) -> T | ApiError:
    """A body into its record, or `invalid_request` naming the field."""
    try:
        return msgspec.json.decode(body, type=record)
    except msgspec.ValidationError as error:
        message = str(error)
        param: str | None = None
        found = _AT.search(message)
        if found is not None:
            param = found.group(1) or None
            message = message[: found.start()]
        return ApiError(
            status=400,
            type=ErrorType.INVALID_REQUEST,
            code="invalid_field",
            message=message,
            param=param,
        )
    except msgspec.DecodeError as error:
        return ApiError(
            status=400,
            type=ErrorType.INVALID_REQUEST,
            code="invalid_body",
            message=str(error),
        )


def request_sha256(endpoint: str, record: msgspec.Struct) -> bytes:
    """What an idempotency key is checked against: the decoded request
    re-encoded (fields in their declared order), so whitespace and key
    order in the merchant's JSON do not matter."""
    return hashlib.sha256(
        endpoint.encode() + b"\n" + msgspec.json.encode(record)
    ).digest()


# --- into our records --------------------------------------------------------------


def _currency(code: str, param: str) -> Currency | ApiError:
    currency = currency_of(code)
    if currency is not None:
        return currency
    return ApiError(
        status=400,
        type=ErrorType.INVALID_REQUEST,
        code="currency_not_supported",
        message=f"{code} is not a currency we take",
        param=param,
    )


def line_skus(lines: list[LineIn]) -> list[MerchantSku]:
    skus: list[MerchantSku] = []
    for line in lines:
        skus.append(line.merchant_sku)
    return skus


SHIP_FROM_MISSING = ApiError(
    status=422,
    type=ErrorType.INVALID_REQUEST,
    code="ship_from_missing",
    message="we have no ship-from address for this merchant: ask us to set one",
)


def sold_lines(
    market: MarketSet,
    classifications: dict[MerchantSku, SkuClassification],
    lines: list[LineIn],
) -> tuple[SoldLine, ...] | ApiError:
    """The lines as our records: each category one of ours and offered,
    each SKU classified by us (docs/design-shipments.md §4)."""
    categories: set[GoodsCategory] = set()
    for category in market.categories:
        categories.add(category.category)
    sold: list[SoldLine] = []
    for number, line in enumerate(lines):
        currency = _currency(line.unit_price.currency, f"lines[{number}].unit_price")
        if isinstance(currency, ApiError):
            return currency
        if line.category not in categories:
            return ApiError(
                status=400,
                type=ErrorType.INVALID_REQUEST,
                code="unknown_category",
                message=f"{line.category!r} is not one of our categories",
                param=f"lines[{number}].category",
            )
        if line.category not in OFFERED_CATEGORIES:
            return ApiError(
                status=422,
                type=ErrorType.INVALID_REQUEST,
                code="category_not_offered",
                message=f"we do not sell {line.category!r} yet",
                param=f"lines[{number}].category",
            )
        classification = classifications.get(line.merchant_sku)
        if classification is None:
            return ApiError(
                status=422,
                type=ErrorType.INVALID_REQUEST,
                code="classification_needed",
                message=(
                    f"we have not classified SKU {line.merchant_sku!r}: "
                    "ask us to before selling it"
                ),
                param=f"lines[{number}].merchant_sku",
            )
        customs = line.customs
        sold.append(
            SoldLine(
                name=line.name,
                quantity=line.quantity,
                unit_price=Money(line.unit_price.amount_minor, currency),
                category=GoodsCategory(line.category),
                merchant_sku=line.merchant_sku,
                customs=Customs(
                    description=customs.description,
                    origin_country=customs.origin_country,
                    weight_g=customs.weight_g,
                    hs_code=classification.hs_code,
                    merchant_hs_code=customs.hs_code,
                ),
                classification_id=classification.id,
                maker_id=None,
                variant_id=None,
            )
        )
    return tuple(sold)


def parcel_of(parcel: ParcelIn) -> Parcel:
    return Parcel(
        weight_g=parcel.weight_g,
        length_mm=parcel.length_mm,
        width_mm=parcel.width_mm,
        height_mm=parcel.height_mm,
    )


def session_draft(
    market: MarketSet,
    classifications: dict[MerchantSku, SkuClassification],
    request: SessionIn,
) -> SessionDraft | ApiError:
    lines = sold_lines(market, classifications, request.lines)
    if isinstance(lines, ApiError):
        return lines
    return SessionDraft(
        lines=lines,
        parcel=parcel_of(request.parcel),
        merchant_reference=request.merchant_reference,
        return_url=request.return_url,
        cancel_url=request.cancel_url,
        after_payment=AfterPayment(request.after_payment),
        storefront_id=None,
    )


def refund_reason(sent: MerchantRefundReason) -> OrderRefundReason:
    match sent:
        case "withdrawal":
            return RefundReason.WITHDRAWAL
        case "defective":
            return RefundReason.DEFECTIVE
        case "not_as_described":
            return RefundReason.NOT_AS_DESCRIBED


def refund_units(lines: list[RefundLineIn]) -> list[RefundUnits]:
    units: list[RefundUnits] = []
    for line in lines:
        units.append(RefundUnits(line.line, line.quantity))
    return units


class CancelIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Cancelling takes no field: a request without a body is this one."""


NO_SHIPMENT_YET = ApiError(
    status=409,
    type=ErrorType.PENDING,
    code="order_not_ready",
    message="the order was paid a moment ago: ask again in a few seconds",
    param="id",
)
TOO_LATE_TO_CANCEL = ApiError(
    status=409,
    type=ErrorType.INVALID_REQUEST,
    code="too_late_to_cancel",
    message="the carrier already has the parcel",
    param="id",
)


def not_refundable_error(refused: NotRefundable) -> ApiError:
    match refused.reason:
        case "unknown_line":
            return ApiError(
                status=422,
                type=ErrorType.INVALID_REQUEST,
                code="unknown_line",
                message="the order has no such line: its first line is 0",
                param="lines",
            )
        case "more_than_left":
            return ApiError(
                status=422,
                type=ErrorType.INVALID_REQUEST,
                code="more_than_left",
                message=(
                    "a line has fewer units left to refund: the order's `refunds`"
                    " show what was refunded already"
                ),
                param="lines",
            )
        case "whole_only":
            return ApiError(
                status=422,
                type=ErrorType.INVALID_REQUEST,
                code="partial_refund_not_supported",
                message=(
                    "the way this order was paid takes no partial refund:"
                    " refund every unit at once"
                ),
                param="lines",
            )
        case "no_amount":
            return ApiError(
                status=422,
                type=ErrorType.INVALID_REQUEST,
                code="nothing_to_refund",
                message="the buyer paid nothing for these units",
                param="lines",
            )
        case "disputed":
            return ApiError(
                status=409,
                type=ErrorType.INVALID_REQUEST,
                code="order_disputed",
                message=(
                    "the buyer's bank disputes this payment: nothing can be refunded"
                    " until that is decided"
                ),
                param="order_id",
            )
        case "taken_by_dispute":
            return ApiError(
                status=422,
                type=ErrorType.INVALID_REQUEST,
                code="refunded_by_dispute",
                message=(
                    "the buyer got money back through their bank: less is left of the"
                    " payment than these units cost"
                ),
                param="lines",
            )
        case "not_confirmed":
            return ApiError(
                status=409,
                type=ErrorType.INVALID_REQUEST,
                code="order_not_confirmed",
                message=(
                    "the order was not confirmed, so nothing of it is sent: while it"
                    " waits, cancel it to refund it whole"
                ),
                param="order_id",
            )
        case "no_units" | "not_everything":
            # `RefundIn` takes at least one unit, and only a cancelled order has to
            # go back whole, which `shipment_cancel_refund` asks for, not a merchant.
            raise AssertionError(refused.reason)


def statement_refused_error(blocker: AnswerBlocker) -> ApiError:
    match blocker:
        case "on_its_way" | "answered":
            return ApiError(
                status=409,
                type=ErrorType.INVALID_REQUEST,
                code="dispute_answered",
                message="we answered this dispute already, and nothing can be added",
                param="id",
            )
        case "over":
            return ApiError(
                status=409,
                type=ErrorType.INVALID_REQUEST,
                code="dispute_over",
                message="this dispute is decided: its `state` says how",
                param="id",
            )
        case "past_deadline":
            return ApiError(
                status=409,
                type=ErrorType.INVALID_REQUEST,
                code="answer_time_over",
                message="its `respond_by` has passed: the bank takes no evidence now",
                param="id",
            )
        case "nothing_to_accept":
            raise AssertionError("a statement is for evidence, never an acceptance")


def claim_not_decided_error(refused: ClaimNotDecided) -> ApiError:
    match refused.reason:
        case "decided_before":
            return ApiError(
                status=409,
                type=ErrorType.INVALID_REQUEST,
                code="return_decided",
                message="this return is decided already: its `state` says how",
                param="id",
            )
        case "staff_decide":
            return ApiError(
                status=409,
                type=ErrorType.INVALID_REQUEST,
                code="answer_time_over",
                message="its `answer_by` has passed: we decide this return now",
                param="id",
            )
        case "refunded":
            return ApiError(
                status=409,
                type=ErrorType.INVALID_REQUEST,
                code="refunded_already",
                message="the buyer was refunded for all of its units already",
                param="id",
            )
        case "reason_missing":
            raise AssertionError("`RejectIn` takes no empty reason")


# --- what goes out -----------------------------------------------------------------


class CustomsOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    description: str
    origin_country: CountryCode
    weight_g: int
    hs_code: HsCode | None  # the merchant's, as sent


class ClassificationOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    hs_code: HsCode  # ours: what we price and declare


class LineOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    name: str
    quantity: int
    unit_price: MoneyOut
    category: GoodsCategory
    merchant_sku: MerchantSku
    customs: CustomsOut
    classification: ClassificationOut


class ParcelOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    weight_g: int
    length_mm: int
    width_mm: int
    height_mm: int


class QuoteOptionOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    key: str
    service: ServiceCode
    name: str
    total: MoneyOut


class RefusalOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    code: str
    message: str


class QuoteOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """The buyer's quote, without its build-up (the estimate gives that)."""

    id: PublicQuoteId
    state: QuoteState
    currency: Currency | None
    valid_until: str | None
    options: list[QuoteOptionOut]
    refusal: RefusalOut | None


def quote_out(stored: StoredQuote) -> QuoteOut:
    quote_id = quote_public_id(stored.id)
    match stored:
        case MadeQuote():
            options: list[QuoteOptionOut] = []
            for option in stored.options:
                options.append(
                    QuoteOptionOut(
                        key=option.key,
                        service=option.service,
                        name=option.service_name,
                        total=money_out(Money(option.total_minor, stored.currency)),
                    )
                )
            return QuoteOut(
                id=quote_id,
                state=QuoteState.MADE,
                currency=stored.currency,
                valid_until=rfc3339_seconds(stored.valid_until),
                options=options,
                refusal=None,
            )
        case RefusedQuote():
            return QuoteOut(
                id=quote_id,
                state=QuoteState.REFUSED,
                currency=None,
                valid_until=None,
                options=[],
                refusal=RefusalOut(stored.code, stored.message),
            )


class SessionOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    id: PublicSessionId
    object: str
    merchant: PublicMerchantId
    state: SessionState
    url: str
    created_at: str
    expires_at: str
    merchant_reference: str | None
    return_url: str
    cancel_url: str
    after_payment: AfterPayment
    parcel: ParcelOut
    lines: list[LineOut]
    ship_to_country: str | None  # the full address comes with orders
    quote: QuoteOut | None
    order_id: PublicOrderId | None  # once paid


def session_out(
    session: CheckoutSession,
    self_url: str,
    ship_to_country: CountryCode | None,
    quote: StoredQuote | None,
    order_id: OrderId | None,
) -> bytes:
    """A session as the API shows it; times through `rfc3339_seconds`."""
    session_id = session_public_id(session.id)
    lines = _lines_out(session.lines)
    parcel = session.parcel
    out = SessionOut(
        id=session_id,
        object="checkout_session",
        merchant=merchant_public_id(session.merchant_id),
        state=session.state,
        url=f"{self_url}/c/{session_id}",
        created_at=rfc3339_seconds(session.created_at),
        expires_at=rfc3339_seconds(session.expires_at),
        merchant_reference=session.merchant_reference,
        return_url=session.return_url,
        cancel_url=session.cancel_url,
        after_payment=session.after_payment,
        parcel=ParcelOut(
            weight_g=parcel.weight_g,
            length_mm=parcel.length_mm,
            width_mm=parcel.width_mm,
            height_mm=parcel.height_mm,
        ),
        lines=lines,
        ship_to_country=None if ship_to_country is None else str(ship_to_country),
        quote=None if quote is None else quote_out(quote),
        order_id=None if order_id is None else order_public_id(order_id),
    )
    return msgspec.json.encode(out)


def _lines_out(sold: tuple[SoldLine, ...]) -> list[LineOut]:
    lines: list[LineOut] = []
    for line in sold:
        customs = line.customs
        lines.append(
            LineOut(
                name=line.name,
                quantity=line.quantity,
                unit_price=money_out(line.unit_price),
                category=line.category,
                merchant_sku=line.merchant_sku,
                customs=CustomsOut(
                    description=customs.description,
                    origin_country=customs.origin_country,
                    weight_g=customs.weight_g,
                    hs_code=customs.merchant_hs_code,
                ),
                classification=ClassificationOut(hs_code=customs.hs_code),
            )
        )
    return lines


# --- orders and the merchant (docs/design-payments.md §6) -------------------------


class ShippingOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    key: str
    service: ServiceCode
    name: str
    transit_days_min: int | None
    transit_days_max: int | None


class AddressOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """The full address, for fulfilment: personal data."""

    name: str
    email: str
    phone: str  # the dial code and the digits: `+6591234567`
    line1: str
    line2: str | None
    city: str
    region: str | None
    postcode: str | None
    country: CountryCode


class MilestoneOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One time the parcel reached a milestone (docs/design-shipments.md §7)."""

    milestone: ShipmentMilestone
    number: int  # the first time is 1; delivered again is 2
    occurred_at: str  # when it happened, or was withdrawn


class ShipmentOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """The order's parcel (docs/design-shipments.md §6): while `labelled`, its
    label is at `label_url` (a PDF, with the merchant's key)."""

    id: PublicShipmentId
    booking: BookingState
    tracking: TrackingStatus
    carrier: CarrierCode
    service: ServiceCode
    tracking_number: TrackingNumber | None
    label_url: str | None
    milestones: list[MilestoneOut]  # in the order reached


type CancellationShown = Literal["asked", "cancelled", "too_late"]


class CancellationOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """That the order was to be cancelled (docs/design-refunds.md §7). `asked`: the
    carrier has not answered yet. `cancelled`: what was left of the order is
    refunded, in its `refunds`. `too_late`: the carrier has the parcel."""

    object: str
    order_id: PublicOrderId
    state: CancellationShown
    asked_at: str


class ConfirmationOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """That the order sells from the shop's own stock, so its label waits for the
    merchant's word (docs/design-storefront.md §7), given in our app."""

    state: ConfirmationState
    confirm_by: str  # refunded then, if it still waits


class RefundLineOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    line: int  # of the order's lines, 0 first
    quantity: int


class RefundOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """Money owed back to the buyer (docs/design-refunds.md §9)."""

    id: PublicRefundId
    object: str
    order_id: PublicOrderId
    reason: RefundReason
    state: RefundState
    amount: MoneyOut  # what the buyer gets
    lines: list[RefundLineOut]
    credit_note_number: str | None  # once issued, moments after the request
    requested_at: str


class OrderOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    id: PublicOrderId
    object: str
    merchant: PublicMerchantId
    checkout_session: PublicSessionId
    merchant_reference: str | None
    state: OrderState
    paid_at: str
    total: MoneyOut
    lines: list[LineOut]  # as the merchant sent them
    shipping: ShippingOut
    ship_to: AddressOut
    invoice_number: str | None  # once issued, moments after payment
    order_url: str  # the buyer's order page, with the invoice
    confirmation: ConfirmationOut | None  # none: it waits for nobody
    shipment: ShipmentOut | None  # made moments after payment or confirmation
    cancellation: CancellationOut | None  # none: nobody asked
    refunds: list[RefundOut]  # oldest first
    returns: list[ReturnOut]  # oldest first
    disputes: list[DisputeOut]  # oldest first


def _cancellation_shown(
    order_id: OrderId, cancellation: Cancellation
) -> CancellationOut:
    state: CancellationShown
    match cancellation.state:
        case CancellationState.ASKED | CancellationState.BY_HAND:
            state = "asked"
        case CancellationState.CANCELLED:
            state = "cancelled"
        case CancellationState.TOO_LATE:
            state = "too_late"
    return CancellationOut(
        object="cancellation",
        order_id=order_public_id(order_id),
        state=state,
        asked_at=rfc3339_seconds(cancellation.asked_at),
    )


def cancellation_out(order_id: OrderId, cancellation: Cancellation) -> bytes:
    return msgspec.json.encode(_cancellation_shown(order_id, cancellation))


def _shipment_out(
    shipment: Shipment, reached: list[ReachedMilestone], self_url: str
) -> ShipmentOut:
    label_url: str | None = None
    match shipment.booking_state:
        case BookingState.LABELLED:
            label_url = (
                f"{self_url}/v1/orders/{order_public_id(shipment.order_id)}/label"
            )
        case (
            BookingState.BOOKING
            | BookingState.DEDUPLICATING
            | BookingState.LABEL_FAILED
            | BookingState.NEEDS_PERSON
            | BookingState.CANCELLING
            | BookingState.CANCELLED
        ):
            pass
    milestones: list[MilestoneOut] = []
    for each in reached:
        milestones.append(
            MilestoneOut(each.milestone, each.number, rfc3339_seconds(each.occurred_at))
        )
    return ShipmentOut(
        id=shipment_public_id(shipment.id),
        booking=shipment.booking_state,
        tracking=shipment.tracking_status,
        carrier=shipment.carrier,
        service=shipment.service,
        tracking_number=shipment.tracking_number,
        label_url=label_url,
        milestones=milestones,
    )


def _refund_shown(refund: OrderRefund) -> RefundOut:
    lines: list[RefundLineOut] = []
    for units in refund.lines:
        lines.append(RefundLineOut(units.line, units.quantity))
    return RefundOut(
        id=refund_public_id(refund.id),
        object="refund",
        order_id=order_public_id(refund.order_id),
        reason=refund.reason,
        state=refund.state,
        amount=money_out(refund.amount),
        lines=lines,
        credit_note_number=refund.credit_note_number,
        requested_at=rfc3339_seconds(refund.requested_at),
    )


def refund_out(refund: OrderRefund) -> bytes:
    return msgspec.json.encode(_refund_shown(refund))


def order_out(
    order: Order,
    session: CheckoutSession,
    quote: MadeQuote,
    address: Address,
    invoice_number: str | None,
    confirmation: Confirmation | None,
    shipment: Shipment | None,
    reached: list[ReachedMilestone],
    cancellation: Cancellation | None,
    refunds: list[OrderRefund],
    returns: list[ReturnSeen],
    disputes: list[MerchantDispute],
    self_url: str,
) -> bytes:
    returns_shown: list[ReturnOut] = []
    for seen in returns:
        returns_shown.append(return_shown(seen))
    disputes_shown: list[DisputeOut] = []
    for dispute in disputes:
        disputes_shown.append(dispute_shown(dispute))
    refunds_shown: list[RefundOut] = []
    for refund in refunds:
        refunds_shown.append(_refund_shown(refund))
    option = quote.options[order.option_no]
    low: int | None = None
    high: int | None = None
    if option.transit is not None:
        low = option.transit.low
        high = option.transit.high
    out = OrderOut(
        id=order_public_id(order.id),
        object="order",
        merchant=merchant_public_id(order.merchant_id),
        checkout_session=session_public_id(order.session_id),
        merchant_reference=session.merchant_reference,
        state=OrderState.PAID,
        paid_at=rfc3339_seconds(order.paid_at),
        total=money_out(Money(option.total_minor, quote.currency)),
        lines=_lines_out(session.lines),
        shipping=ShippingOut(
            key=option.key,
            service=option.service,
            name=option.service_name,
            transit_days_min=low,
            transit_days_max=high,
        ),
        ship_to=AddressOut(
            name=address.name,
            email=address.email,
            phone=f"{address.phone_dial_code}{address.phone_number}",
            line1=address.line1,
            line2=address.line2,
            city=address.city,
            region=address.region,
            postcode=address.postcode,
            country=address.country,
        ),
        invoice_number=invoice_number,
        order_url=f"{self_url}/o/{order.buyer_token}",
        confirmation=(
            None
            if confirmation is None
            else ConfirmationOut(
                confirmation.state, rfc3339_seconds(confirmation.expires_at)
            )
        ),
        shipment=(
            None if shipment is None else _shipment_out(shipment, reached, self_url)
        ),
        cancellation=(
            None
            if cancellation is None
            else _cancellation_shown(order.id, cancellation)
        ),
        refunds=refunds_shown,
        returns=returns_shown,
        disputes=disputes_shown,
    )
    return msgspec.json.encode(out)


type Email = Annotated[str, Meta(pattern=r"^[^@\s\x00]+@[^@\s\x00]+$", max_length=254)]


class SettingsIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The merchant's own settings; every field is sent, null clears it."""

    support_email: Email | None


class MerchantOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    id: PublicMerchantId
    object: str
    display_name: str
    kyb_state: KybState  # ours: only `approved` takes payments
    support_email: str | None


def merchant_out(seller: Merchant) -> bytes:
    return msgspec.json.encode(
        MerchantOut(
            id=merchant_public_id(seller.id),
            object="merchant",
            display_name=seller.display_name,
            kyb_state=seller.kyb_state,
            support_email=seller.support_email,
        )
    )
