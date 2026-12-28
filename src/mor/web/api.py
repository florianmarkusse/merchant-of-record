"""The merchant API's handlers (design-merchant-surfaces §4;
docs/design-quote.md §5, 4d-1).

Bearer keys, no cookies: a cross-site page cannot send one, so the
cross-site rule for POSTs is met by the key itself.

Order of work for a POST that changes state: authenticate, read the
Idempotency-Key, decode the body, then claim the key in the transaction
that does the work. A replay or a reused key answers there. A refusal
after the claim rolls back, so the key stays free for the corrected
request.
"""

import random
from datetime import UTC, datetime, time, timedelta

import msgspec
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import Response

from mor.audit import Actor, ActorKind
from mor.checkout.countries import sold_into
from mor.checkout.quotes import StoredQuote, read_made_quote, read_quote
from mor.checkout.sessions import create_session, read_address, read_session
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.disputes.answers import StatementAdded, add_statement
from mor.disputes.review import (
    MerchantDispute,
    disputes_of_order,
    merchant_dispute,
    merchant_disputes,
)
from mor.ids import ActorId, ApiIdempotencyKey, CountryCode
from mor.invoices.store import invoice_for_order
from mor.markets.store import market_in_force
from mor.merchants.classifications import classifications_of
from mor.merchants.idempotency import (
    Claimed,
    KeyReused,
    Replay,
    claim_key,
    store_response,
)
from mor.merchants.records import Authenticated, VendorAskSource
from mor.merchants.return_settings import (
    return_settings_in_force,
    set_return_settings,
)
from mor.merchants.ship_from import ship_from_in_force
from mor.merchants.store import (
    authenticate,
    key_env,
    read_merchant,
    set_support_email,
    share_merchant,
)
from mor.orders.store import lock_order, order_by_session, read_order
from mor.payouts.balance import merchant_balance
from mor.payouts.run import holds_left
from mor.payouts.told import PayoutFacts, merchant_payout, merchant_payouts
from mor.public_ids import (
    parse_dispute_id,
    parse_order_id,
    parse_payout_id,
    parse_refund_id,
    parse_return_id,
    parse_session_id,
)
from mor.quote.build import InputsMissing, Quote, QuoteLine, QuoteRequest
from mor.quote.estimates import DayLimit, LimitReached, ask_within_limit, estimate
from mor.quote.inputs import Asked
from mor.quote.refusals import Refusal
from mor.quote.returning import counts_placeholders
from mor.refunds.requests import NotRefundable, request_refund
from mor.refunds.review import merchant_refund, refunds_of_order
from mor.returns.requests import ClaimNotDecided, approve_claim, reject_claim
from mor.returns.review import (
    ReturnSeen,
    merchant_return,
    merchant_returns,
    returns_of_order,
)
from mor.shipments.cancellations import read_cancellation
from mor.shipments.cancelling import IsAReturn, OnItsWay, ask_cancel
from mor.shipments.records import (
    Cancellation,
    CancellationState,
    DocumentKind,
    ReachedMilestone,
)
from mor.shipments.store import merchant_document, order_shipment, reached_milestones
from mor.web.api_dispute_wire import (
    DisputeListIn,
    StatementIn,
    dispute_list_out,
    dispute_out,
)
from mor.web.api_estimates import estimate_out, refusal_error
from mor.web.api_payout_wire import PayoutListIn, balance_out, payout_list_out
from mor.web.api_return_wire import ReturnListIn, return_list_out, return_out
from mor.web.api_returns import (
    ReturnsIn,
    return_choices,
    returns_out,
)
from mor.web.api_wire import (
    NO_SHIPMENT_YET,
    SHIP_FROM_MISSING,
    TOO_LATE_TO_CANCEL,
    ApiError,
    ApproveIn,
    CancelIn,
    ErrorType,
    EstimateIn,
    RefundIn,
    RejectIn,
    SessionIn,
    SettingsIn,
    cancellation_out,
    claim_not_decided_error,
    decode,
    error_response,
    json_response,
    line_skus,
    merchant_out,
    not_refundable_error,
    order_out,
    parcel_of,
    refund_out,
    refund_reason,
    refund_units,
    request_sha256,
    session_draft,
    session_out,
    sold_lines,
    statement_refused_error,
)


ESTIMATE_RETRY_S = 2
MAX_IDEMPOTENCY_KEY = 255
RETURNS_SHOWN = 100
DISPUTES_SHOWN = 100
PAYOUTS_SHOWN = 12  # a year of them, each with all its orders

AUTH_FAILED = ApiError(
    status=401,
    type=ErrorType.AUTHENTICATION,
    code="authentication_failed",
    message="send a valid API key as `Authorization: Bearer sk_…`",
)
KEY_REUSED = ApiError(
    status=409,
    type=ErrorType.IDEMPOTENCY,
    code="idempotency_key_reused",
    message="this Idempotency-Key was used for a different request",
)
NO_SUCH_ORDER = ApiError(
    status=404,
    type=ErrorType.NOT_FOUND,
    code="not_found",
    message="no such order",
    param="id",
)
NO_SUCH_RETURN = ApiError(
    status=404,
    type=ErrorType.NOT_FOUND,
    code="not_found",
    message="no such return",
    param="id",
)
NO_SUCH_DISPUTE = ApiError(
    status=404,
    type=ErrorType.NOT_FOUND,
    code="not_found",
    message="no such dispute",
    param="id",
)
NO_MARKET = ApiError(
    status=503,
    type=ErrorType.UNAVAILABLE,
    code="no_market_data",
    message="pricing is not available yet",
)
KEY_MISSING = ApiError(
    status=400,
    type=ErrorType.INVALID_REQUEST,
    code="idempotency_key_missing",
    message="send an Idempotency-Key header of 1 to 255 characters",
)


async def _authenticated(
    conn: Connection, request: Request, settings: Settings
) -> Authenticated | None:
    return await authenticate(
        conn, request.headers.get("authorization"), key_env(settings.environment)
    )


def _idempotency_key(request: Request) -> ApiIdempotencyKey | None:
    key = ApiIdempotencyKey(request.headers.get("idempotency-key", ""))
    if not key or len(key) > MAX_IDEMPOTENCY_KEY:
        return None
    return key


async def create_checkout_session(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    # A slow sender must not hold the transaction open.
    raw = await request.body()
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn) as tx,
    ):
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        key = _idempotency_key(request)
        if key is None:
            return error_response(KEY_MISSING)
        decoded = decode(raw, SessionIn)
        if isinstance(decoded, ApiError):
            return error_response(decoded)
        merchant_id = auth.merchant.id
        claim = await claim_key(
            conn,
            merchant_id,
            key,
            request_sha256("checkout_sessions", decoded),
            now,
        )
        match claim:
            case Replay(status=status, response=stored):
                return json_response(status, stored)
            case KeyReused():
                return error_response(KEY_REUSED)
            case Claimed():
                pass
        # A refusal from here on rolls the claim back.
        market = await market_in_force(conn)
        if market is None:
            tx.force_rollback = True
            return error_response(NO_MARKET)
        if await ship_from_in_force(conn, merchant_id) is None:
            tx.force_rollback = True
            return error_response(SHIP_FROM_MISSING)
        await share_merchant(conn, merchant_id)
        classifications = await classifications_of(
            conn, merchant_id, line_skus(decoded.lines)
        )
        draft = session_draft(market, classifications, decoded)
        if isinstance(draft, ApiError):
            tx.force_rollback = True
            return error_response(draft)
        actor = Actor(ActorKind.MERCHANT_API_KEY, ActorId(str(auth.key_id)))
        session = await create_session(conn, merchant_id, draft, actor, now, rng)
        body = session_out(session, settings.self_url, None, None, None)
        await store_response(conn, merchant_id, key, 201, body)
    return json_response(201, body)


async def get_checkout_session(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    not_found = ApiError(
        status=404,
        type=ErrorType.NOT_FOUND,
        code="not_found",
        message="no such checkout session",
        param="id",
    )
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        session_id = parse_session_id(request.path_params["session_id"])
        if session_id is None:
            return error_response(not_found)
        session = await read_session(conn, auth.merchant.id, session_id)
        if session is None:
            return error_response(not_found)
        country: CountryCode | None = None
        if session.address_id is not None:
            address = await read_address(conn, session.address_id)
            assert address is not None
            country = address.country
        quote: StoredQuote | None = None
        if session.quote_id is not None:
            quote = await read_quote(conn, session.quote_id)
        order = await order_by_session(conn, session.id)
    order_id = None if order is None else order.id
    return json_response(
        200, session_out(session, settings.self_url, country, quote, order_id)
    )


async def get_order(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    """The merchant's own order, with the full address for fulfilment
    (docs/design-payments.md §6); another merchant's is a 404."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        order_id = parse_order_id(request.path_params["order_id"])
        if order_id is None:
            return error_response(NO_SUCH_ORDER)
        order = await read_order(conn, auth.merchant.id, order_id)
        if order is None:
            return error_response(NO_SUCH_ORDER)
        session = await read_session(conn, auth.merchant.id, order.session_id)
        assert session is not None
        quote = await read_made_quote(conn, order.quote_id)
        address = await read_address(conn, order.address_id)
        assert address is not None
        tax_invoice = await invoice_for_order(conn, order.id)
        shipment = await order_shipment(conn, order.id)
        reached: list[ReachedMilestone] = []
        cancellation: Cancellation | None = None
        if shipment is not None:
            reached = await reached_milestones(conn, shipment.id)
            cancellation = await read_cancellation(conn, shipment.id)
        refunds = await refunds_of_order(conn, order.id)
        returns = await returns_of_order(conn, order.id, now)
        disputes = await disputes_of_order(conn, order.id, now)
    number = None if tax_invoice is None else tax_invoice.number_text
    return json_response(
        200,
        order_out(
            order,
            session,
            quote,
            address,
            number,
            shipment,
            reached,
            cancellation,
            refunds,
            returns,
            disputes,
            settings.self_url,
        ),
    )


async def get_order_label(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    """The merchant's own order's shipping label, a PDF, once booked
    (docs/design-shipments.md §6). Before that, once it is to be cancelled, or for
    another merchant's order, a 404."""
    not_found = ApiError(
        status=404,
        type=ErrorType.NOT_FOUND,
        code="not_found",
        message="no label for this order",
        param="id",
    )
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        order_id = parse_order_id(request.path_params["order_id"])
        if order_id is None:
            return error_response(not_found)
        label = await merchant_document(
            conn, auth.merchant.id, order_id, DocumentKind.LABEL
        )
    if label is None:
        return error_response(not_found)
    return Response(label.body, media_type=label.content_type)


async def create_refund(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Units of the merchant's own order back to its buyer
    (docs/design-refunds.md §9). What comes of it is the refund's `state`."""
    # A slow sender must not hold the transaction open.
    raw = await request.body()
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn) as tx,
    ):
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        key = _idempotency_key(request)
        if key is None:
            return error_response(KEY_MISSING)
        decoded = decode(raw, RefundIn)
        if isinstance(decoded, ApiError):
            return error_response(decoded)
        merchant_id = auth.merchant.id
        claim = await claim_key(
            conn, merchant_id, key, request_sha256("refunds", decoded), now
        )
        match claim:
            case Replay(status=status, response=stored):
                return json_response(status, stored)
            case KeyReused():
                return error_response(KEY_REUSED)
            case Claimed():
                pass
        # A refusal from here on rolls the claim back.
        order_id = parse_order_id(str(decoded.order_id))
        own = None
        if order_id is not None:
            own = await read_order(conn, merchant_id, order_id)
        if own is None:
            tx.force_rollback = True
            return error_response(
                ApiError(
                    status=404,
                    type=ErrorType.NOT_FOUND,
                    code="not_found",
                    message="no such order",
                    param="order_id",
                )
            )
        order = await lock_order(conn, own.id)
        assert order is not None, own.id  # nothing deletes an order
        made = await request_refund(
            conn,
            order,
            refund_reason(decoded.reason),
            refund_units(decoded.lines),
            Actor(ActorKind.MERCHANT_API_KEY, ActorId(str(auth.key_id))),
            now,
            rng,
        )
        if isinstance(made, NotRefundable):
            tx.force_rollback = True
            return error_response(not_refundable_error(made))
        refund = await merchant_refund(conn, merchant_id, made.refund_id)
        assert refund is not None, made.refund_id
        body = refund_out(refund)
        await store_response(conn, merchant_id, key, 201, body)
    return json_response(201, body)


async def cancel_order(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """The merchant's own order not to be sent (docs/design-refunds.md §7). The
    carrier decides, so the answer may be `asked`: the order's `cancellation` says
    how it ended."""
    raw = await request.body()
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn) as tx,
    ):
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        key = _idempotency_key(request)
        if key is None:
            return error_response(KEY_MISSING)
        decoded = decode(raw if raw else b"{}", CancelIn)
        if isinstance(decoded, ApiError):
            return error_response(decoded)
        merchant_id = auth.merchant.id
        order_id = parse_order_id(request.path_params["order_id"])
        own = None
        if order_id is not None:
            own = await read_order(conn, merchant_id, order_id)
        if own is None:
            return error_response(NO_SUCH_ORDER)
        claim = await claim_key(
            conn,
            merchant_id,
            key,
            request_sha256(f"orders/{own.id}/cancel", decoded),
            now,
        )
        match claim:
            case Replay(status=status, response=stored):
                return json_response(status, stored)
            case KeyReused():
                return error_response(KEY_REUSED)
            case Claimed():
                pass
        # A refusal from here on rolls the claim back.
        shipment = await order_shipment(conn, own.id)
        if shipment is None:
            tx.force_rollback = True
            return error_response(NO_SHIPMENT_YET)
        asked = await ask_cancel(
            conn,
            shipment.id,
            Actor(ActorKind.MERCHANT_API_KEY, ActorId(str(auth.key_id))),
            now,
            rng,
        )
        assert not isinstance(asked, IsAReturn)  # `order_shipment` gives no return
        if isinstance(asked, OnItsWay) or asked.state == CancellationState.TOO_LATE:
            tx.force_rollback = True
            return error_response(TOO_LATE_TO_CANCEL)
        body = cancellation_out(own.id, asked)
        await store_response(conn, merchant_id, key, 200, body)
    return json_response(200, body)


async def get_refund(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    """A refund of the merchant's own order; any other is a 404."""
    not_found = ApiError(
        status=404,
        type=ErrorType.NOT_FOUND,
        code="not_found",
        message="no such refund",
        param="id",
    )
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        refund_id = parse_refund_id(request.path_params["refund_id"])
        if refund_id is None:
            return error_response(not_found)
        refund = await merchant_refund(conn, auth.merchant.id, refund_id)
    if refund is None:
        return error_response(not_found)
    return json_response(200, refund_out(refund))


async def list_returns(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    """What buyers sent back or claim (docs/design-refunds.md §9), the newest first."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        try:
            sent = msgspec.convert(dict(request.query_params), ReturnListIn)
        except msgspec.ValidationError as error:
            return error_response(
                ApiError(
                    status=400,
                    type=ErrorType.INVALID_REQUEST,
                    code="invalid_field",
                    message=str(error),
                )
            )
        after: ReturnSeen | None = None
        if sent.starting_after:
            after_id = parse_return_id(sent.starting_after)
            if after_id is not None:
                after = await merchant_return(conn, auth.merchant.id, after_id, now)
            if after is None:
                return error_response(
                    ApiError(
                        status=400,
                        type=ErrorType.INVALID_REQUEST,
                        code="invalid_field",
                        message="no such return",
                        param="starting_after",
                    )
                )
        # One more than shown says whether there are more.
        found = await merchant_returns(
            conn, auth.merchant.id, sent.state, after, now, RETURNS_SHOWN + 1
        )
    has_more = len(found) > RETURNS_SHOWN
    return json_response(200, return_list_out(found[:RETURNS_SHOWN], has_more))


async def get_return(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    """A return of the merchant's own order; any other is a 404."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        return_id = parse_return_id(request.path_params["return_id"])
        if return_id is None:
            return error_response(NO_SUCH_RETURN)
        seen = await merchant_return(conn, auth.merchant.id, return_id, now)
    if seen is None:
        return error_response(NO_SUCH_RETURN)
    return json_response(200, return_out(seen))


async def decide_return(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    record: type[ApproveIn] | type[RejectIn],
    now: datetime,
    rng: random.Random,
) -> Response:
    """A claim approved or refused by its merchant, as the body's `record` says, until
    its `answer_by` (docs/design-refunds.md §8)."""
    raw = await request.body()
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn) as tx,
    ):
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        key = _idempotency_key(request)
        if key is None:
            return error_response(KEY_MISSING)
        decoded = decode(raw if raw else b"{}", record)
        if isinstance(decoded, ApiError):
            return error_response(decoded)
        merchant_id = auth.merchant.id
        return_id = parse_return_id(request.path_params["return_id"])
        own = None
        if return_id is not None:
            own = await merchant_return(conn, merchant_id, return_id, now)
        if own is None:
            return error_response(NO_SUCH_RETURN)
        actor = Actor(ActorKind.MERCHANT_API_KEY, ActorId(str(auth.key_id)))
        match decoded:
            case ApproveIn():
                endpoint = f"returns/{own.id}/approve"
            case RejectIn():
                endpoint = f"returns/{own.id}/reject"
        claim = await claim_key(
            conn, merchant_id, key, request_sha256(endpoint, decoded), now
        )
        match claim:
            case Replay(status=status, response=stored):
                return json_response(status, stored)
            case KeyReused():
                return error_response(KEY_REUSED)
            case Claimed():
                pass
        # A refusal from here on rolls the claim back.
        match decoded:
            case ApproveIn():
                decided = await approve_claim(conn, own.id, actor, now, rng)
            case RejectIn(reason=because):
                decided = await reject_claim(conn, own.id, because, actor, now, rng)
        if isinstance(decided, ClaimNotDecided):
            tx.force_rollback = True
            return error_response(claim_not_decided_error(decided))
        seen = await merchant_return(conn, merchant_id, own.id, now)
        assert seen is not None, own.id
        body = return_out(seen)
        await store_response(conn, merchant_id, key, 200, body)
    return json_response(200, body)


async def list_disputes(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    """What buyers' banks ask about or took back (docs/design-disputes.md §4), the
    newest first."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        try:
            sent = msgspec.convert(dict(request.query_params), DisputeListIn)
        except msgspec.ValidationError as error:
            return error_response(
                ApiError(
                    status=400,
                    type=ErrorType.INVALID_REQUEST,
                    code="invalid_field",
                    message=str(error),
                )
            )
        after: MerchantDispute | None = None
        if sent.starting_after:
            after_id = parse_dispute_id(sent.starting_after)
            if after_id is not None:
                after = await merchant_dispute(conn, auth.merchant.id, after_id, now)
            if after is None:
                return error_response(
                    ApiError(
                        status=400,
                        type=ErrorType.INVALID_REQUEST,
                        code="invalid_field",
                        message="no such dispute",
                        param="starting_after",
                    )
                )
        # One more than shown says whether there are more.
        found = await merchant_disputes(
            conn,
            auth.merchant.id,
            sent.state,
            None if after is None else after.seen,
            now,
            DISPUTES_SHOWN + 1,
        )
    has_more = len(found) > DISPUTES_SHOWN
    return json_response(200, dispute_list_out(found[:DISPUTES_SHOWN], has_more))


async def get_dispute(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    """A dispute of the merchant's own order; any other is a 404."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        dispute_id = parse_dispute_id(request.path_params["dispute_id"])
        if dispute_id is None:
            return error_response(NO_SUCH_DISPUTE)
        found = await merchant_dispute(conn, auth.merchant.id, dispute_id, now)
    if found is None:
        return error_response(NO_SUCH_DISPUTE)
    return json_response(200, dispute_out(found))


async def get_balance(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    """What a payout run would find now (docs/design-payouts.md §2)."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        balance = await merchant_balance(conn, auth.merchant.id, now)
        holds = await holds_left(conn, auth.merchant.id)
    return json_response(200, balance_out(balance.currencies, holds))


async def list_payouts(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    """Each month's payout with its orders (docs/design-payouts.md §12), the newest
    first."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        try:
            sent = msgspec.convert(dict(request.query_params), PayoutListIn)
        except msgspec.ValidationError as error:
            return error_response(
                ApiError(
                    status=400,
                    type=ErrorType.INVALID_REQUEST,
                    code="invalid_field",
                    message=str(error),
                )
            )
        after: PayoutFacts | None = None
        if sent.starting_after:
            after_id = parse_payout_id(sent.starting_after)
            if after_id is not None:
                after = await merchant_payout(conn, auth.merchant.id, after_id)
            if after is None:
                return error_response(
                    ApiError(
                        status=400,
                        type=ErrorType.INVALID_REQUEST,
                        code="invalid_field",
                        message="no such payout",
                        param="starting_after",
                    )
                )
        # One more than shown says whether there are more.
        found = await merchant_payouts(conn, auth.merchant.id, after, PAYOUTS_SHOWN + 1)
    has_more = len(found) > PAYOUTS_SHOWN
    return json_response(200, payout_list_out(found[:PAYOUTS_SHOWN], has_more))


async def add_dispute_statement(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    """What the merchant tells us for our evidence, for as long as that is not sent
    (docs/design-disputes.md §4)."""
    raw = await request.body()
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn) as tx,
    ):
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        key = _idempotency_key(request)
        if key is None:
            return error_response(KEY_MISSING)
        decoded = decode(raw, StatementIn)
        if isinstance(decoded, ApiError):
            return error_response(decoded)
        merchant_id = auth.merchant.id
        dispute_id = parse_dispute_id(request.path_params["dispute_id"])
        own = None
        if dispute_id is not None:
            own = await merchant_dispute(conn, merchant_id, dispute_id, now)
        if own is None:
            return error_response(NO_SUCH_DISPUTE)
        claim = await claim_key(
            conn,
            merchant_id,
            key,
            request_sha256(f"disputes/{own.seen.id}/statements", decoded),
            now,
        )
        match claim:
            case Replay(status=status, response=stored):
                return json_response(status, stored)
            case KeyReused():
                return error_response(KEY_REUSED)
            case Claimed():
                pass
        # A refusal from here on rolls the claim back.
        added = await add_statement(
            conn,
            own.seen.id,
            decoded.text,
            Actor(ActorKind.MERCHANT_API_KEY, ActorId(str(auth.key_id))),
            now,
        )
        if not isinstance(added, StatementAdded):
            tx.force_rollback = True
            return error_response(statement_refused_error(added))
        told = await merchant_dispute(conn, merchant_id, own.seen.id, now)
        assert told is not None, own.seen.id
        body = dispute_out(told)
        await store_response(conn, merchant_id, key, 201, body)
    return json_response(201, body)


async def get_merchant(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
    if auth is None:
        return error_response(AUTH_FAILED)
    return json_response(200, merchant_out(auth.merchant))


async def post_merchant_settings(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    """The merchant's own settings (docs/design-payments.md §6). No
    Idempotency-Key: setting the same values again changes nothing."""
    # A slow sender must not hold the transaction open.
    raw = await request.body()
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        async with transaction(conn):
            auth = await _authenticated(conn, request, settings)
            if auth is None:
                return error_response(AUTH_FAILED)
            decoded = decode(raw, SettingsIn)
            if isinstance(decoded, ApiError):
                return error_response(decoded)
            actor = Actor(ActorKind.MERCHANT_API_KEY, ActorId(str(auth.key_id)))
            await set_support_email(
                conn, auth.merchant.id, decoded.support_email, actor, now
            )
        seller = await read_merchant(conn, auth.merchant.id)
        assert seller is not None
    return json_response(200, merchant_out(seller))


async def get_returns(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    """What the merchant chose for goods sent back, and what applies in each country
    we sell into (docs/design-refunds.md §8)."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        market = await market_in_force(conn)
        if market is None:
            return error_response(NO_MARKET)
        held = await return_settings_in_force(conn, auth.merchant.id)
    sold = sold_into(market, now.date())
    return json_response(
        200, returns_out(market, held, sold, counts_placeholders(settings.environment))
    )


async def post_returns(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Every setting at once. No Idempotency-Key: the same settings again change
    nothing."""
    # A slow sender must not hold the transaction open.
    raw = await request.body()
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        async with transaction(conn):
            auth = await _authenticated(conn, request, settings)
            if auth is None:
                return error_response(AUTH_FAILED)
            market = await market_in_force(conn)
            if market is None:
                return error_response(NO_MARKET)
            decoded = decode(raw, ReturnsIn)
            if isinstance(decoded, ApiError):
                return error_response(decoded)
            sold = sold_into(market, now.date())
            choices = return_choices(decoded, sold)
            if isinstance(choices, ApiError):
                return error_response(choices)
            actor = Actor(ActorKind.MERCHANT_API_KEY, ActorId(str(auth.key_id)))
            await set_return_settings(conn, auth.merchant.id, choices, actor, now, rng)
        held = await return_settings_in_force(conn, auth.merchant.id)
    return json_response(
        200, returns_out(market, held, sold, counts_placeholders(settings.environment))
    )


def _next_utc_midnight_s(now: datetime) -> int:
    midnight = datetime.combine(now.date() + timedelta(days=1), time(), tzinfo=UTC)
    return max(1, int((midnight - now).total_seconds()))


async def create_estimate(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """No Idempotency-Key: an estimate stores nothing but asks, and asks are
    deduplicated by their own guards (answer 3 of 19-Nov-2026)."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        auth = await _authenticated(conn, request, settings)
        if auth is None:
            return error_response(AUTH_FAILED)
        decoded = decode(await request.body(), EstimateIn)
        if isinstance(decoded, ApiError):
            return error_response(decoded)
        market = await market_in_force(conn)
        if market is None:
            return error_response(NO_MARKET)
        ship_from = await ship_from_in_force(conn, auth.merchant.id)
        if ship_from is None:
            return error_response(SHIP_FROM_MISSING)
        classifications = await classifications_of(
            conn, auth.merchant.id, line_skus(decoded.lines)
        )
        lines = sold_lines(market, classifications, decoded.lines)
        if isinstance(lines, ApiError):
            return error_response(lines)
        quote_lines: list[QuoteLine] = []
        for line in lines:
            quote_lines.append(
                QuoteLine(
                    category=line.category,
                    hs_code=line.customs.hs_code,
                    origin=line.customs.origin_country,
                    quantity=line.quantity,
                    unit_price=line.unit_price,
                )
            )
        quote_request = QuoteRequest(
            origin=ship_from.country,
            destination=decoded.country,
            lines=tuple(quote_lines),
            parcel=parcel_of(decoded.parcel),
            on=now.date(),
            now=now,
        )
        result = await estimate(conn, market, quote_request, settings.environment)
        match result:
            case Quote():
                return json_response(200, estimate_out(result))
            case Refusal():
                return error_response(refusal_error(result))
            case InputsMissing():
                return error_response(await _ask(conn, auth, result, now, rng))


async def _ask(
    conn: Connection,
    auth: Authenticated,
    missing: InputsMissing,
    now: datetime,
    rng: random.Random,
) -> ApiError:
    """Ask for what is missing, within the merchant's daily cap on new
    lookups, and answer `estimate_pending`; or `rate_limited` with nothing
    asked. Commits what it asked."""
    pending = ApiError(
        status=503,
        type=ErrorType.PENDING,
        code="estimate_pending",
        message="prices are being fetched: send the same request again shortly",
        retry_after_s=ESTIMATE_RETRY_S,
    )
    seller = auth.merchant
    async with transaction(conn) as tx:
        asked = await ask_within_limit(
            conn,
            seller.id,
            DayLimit(VendorAskSource.API, seller.daily_vendor_asks),
            missing,
            Actor(ActorKind.MERCHANT_API_KEY, ActorId(str(auth.key_id))),
            now,
            rng,
        )
        match asked:
            case Asked():
                return pending
            case LimitReached():
                tx.force_rollback = True
                return ApiError(
                    status=429,
                    type=ErrorType.RATE_LIMITED,
                    code="rate_limited",
                    message="today's limit of new duty and carrier lookups is reached",
                    retry_after_s=_next_utc_midnight_s(now),
                )
            case Refusal():
                tx.force_rollback = True
                return refusal_error(asked)
