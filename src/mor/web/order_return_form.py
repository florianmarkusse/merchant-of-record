"""The buyer asks for a return (docs/design-refunds.md §8): withdrawing from the
contract, or a claim about faulty goods. The order page's link leads here, and this
page's button sends it, the two steps EU law asks of a withdrawal
(docs/research/product-compliance/06-consumer-law-liability.md).

    GET, POST  /o/{token}/withdraw
    GET, POST  /o/{token}/claim
    GET        /o/{token}/returns/{number}/label.pdf

The link's token is the bearer secret, as on the order page (`mor.web.order_pages`).
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from html_builder import (
    Child,
    Html,
    a,
    body,
    button,
    document,
    form,
    h1,
    h2,
    header,
    html,
    input_,
    label,
    li,
    main,
    option,
    p,
    section,
    select,
    span,
    textarea,
    ul,
)
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.checkout.addresses import Address
from mor.checkout.records import SoldLine
from mor.checkout.sessions import read_address, session_by_id
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.ids import OrderId
from mor.merchants.store import read_merchant
from mor.orders.store import Order, lock_order, order_by_token
from mor.public_ids import order_public_id
from mor.refunds.records import RefundReason
from mor.returns.records import ReturnReason, ReturnUnits
from mor.returns.requests import (
    AskedBefore,
    MayReturn,
    NotReturnable,
    NotReturnableReason,
    ReturnAsked,
    ask_return,
    may_return,
)
from mor.returns.review import one_return, return_label
from mor.returns.store import order_returns
from mor.web.forms import read_form, same_origin
from mor.web.order_html import buyer_footer, buyer_head
from mor.web.order_pages import BUYER, PRIVATE, WITH_FORM, not_found, pdf_response


type Way = Literal["withdraw", "claim"]

EXPLANATION_MAX = 2000
UNITS_DIGITS = 5  # a line holds 10,000 units at most
NUMBER_DIGITS = 6


# --- what the form sent -------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Sent:
    """As the buyer filled it in, to show again where it is refused."""

    number: int
    reason: ReturnReason | None  # none: a claim that does not say
    explanation: str
    units: dict[int, str]  # by line, as typed


def _digits(text: str, most: int) -> int | None:
    if not (text.isascii() and text.isdigit() and len(text) <= most):
        return None
    return int(text)


def _units_field(line: int) -> str:
    return f"units-{line}"


def _claimed(text: str) -> ReturnReason | None:
    match text:
        case RefundReason.DEFECTIVE.value:
            return RefundReason.DEFECTIVE
        case RefundReason.NOT_AS_DESCRIBED.value:
            return RefundReason.NOT_AS_DESCRIBED
        case _:
            return None


def _read(way: Way, fields: dict[str, str], line_count: int) -> _Sent | None:
    """None: not a form of ours."""
    number = _digits(fields.get("number", ""), NUMBER_DIGITS)
    # A browser counts a line break as one character and sends two.
    explanation = fields.get("explanation", "").replace("\r\n", "\n").strip()
    if (
        number is None
        or len(explanation) > EXPLANATION_MAX
        or "\x00" in explanation  # PostgreSQL stores none in text
    ):
        return None
    units: dict[int, str] = {}
    for line in range(line_count):
        units[line] = fields.get(_units_field(line), "").strip()
    reason: ReturnReason | None
    match way:
        case "withdraw":
            reason = RefundReason.WITHDRAWAL
            explanation = ""  # a withdrawal needs no reason, and is asked for none
        case "claim":
            reason = _claimed(fields.get("reason", ""))
    return _Sent(number=number, reason=reason, explanation=explanation, units=units)


def _wanted(sent: _Sent) -> tuple[ReturnUnits, ...] | None:
    """In the lines' order. None: a number we cannot read."""
    units: list[ReturnUnits] = []
    for line, text in sorted(sent.units.items()):
        quantity = _digits(text or "0", UNITS_DIGITS)
        if quantity is None:
            return None
        if quantity > 0:
            units.append(ReturnUnits(line, quantity))
    return tuple(units)


# --- the page -----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _View:
    token: str
    order_id: OrderId
    merchant_name: str
    buyer: Address
    sold: tuple[SoldLine, ...]
    way: Way
    offered: MayReturn | NotReturnable
    sent: _Sent
    refused: str | None


def _refusal(reason: NotReturnableReason, merchant_name: str) -> str:
    match reason:
        case "number_ahead":
            return "This form is out of date. Check it and send it again."
        case "no_units":
            return "Choose at least one item."
        case "unknown_line" | "more_than_left":
            return (
                "Some of these items are refunded or in another return already."
                " Choose from what is left."
            )
        case "whole_only":
            return "The way you paid lets us refund only everything at once."
        case "not_sent":
            return (
                "The carrier does not have your parcel yet. You can cancel the order"
                " on its page instead."
            )
        case "not_with_buyer":
            return (
                "Your parcel did not reach you, so there is nothing to send back."
                f" Contact {merchant_name} about your order."
            )
        case "not_delivered":
            return "Your parcel is not delivered yet. Tell us once you have seen it."
        case "not_explained":
            return "Tell us what is wrong with the goods."
        case "window_closed":
            return "The time to change your mind is over."


def _title(way: Way) -> str:
    match way:
        case "withdraw":
            return "Withdraw from the contract"
        case "claim":
            return "Report a problem with the goods"


def _units(view: _View, offered: MayReturn) -> list[Child]:
    """What to send back. Nothing to choose where there is one unit, or all or
    nothing."""
    total = 0
    for units in offered.free:
        total += units.quantity
    fixed = offered.whole_only or total == 1
    shown: list[Child] = []
    items: list[Child] = []
    for units in offered.free:
        name = view.sold[units.line].name
        field = _units_field(units.line)
        if fixed:
            items.append(li({}, f"{units.quantity} × {name}"))
            shown.append(
                input_({"type": "hidden", "name": field, "value": str(units.quantity)})
            )
            continue
        shown.append(
            label(
                {},
                span({}, f"How many of {name} (you have {units.quantity})"),
                input_(
                    {
                        "type": "number",
                        "name": field,
                        "min": "0",
                        "max": str(units.quantity),
                        "value": view.sent.units.get(units.line, ""),
                    }
                ),
            )
        )
    if items:
        shown.append(ul({}, items))
    if offered.whole_only and total > 1:
        shown.append(p({}, _refusal("whole_only", view.merchant_name)))
    return shown


def _claim_fields(sent: _Sent) -> list[Child]:
    options: list[Child] = [option({"value": ""}, "Choose one")]
    for reason, words in (
        (RefundReason.DEFECTIVE, "They are broken or faulty"),
        (RefundReason.NOT_AS_DESCRIBED, "They are not as described"),
    ):
        options.append(
            option({"value": reason.value, "selected": sent.reason == reason}, words)
        )
    return [
        label(
            {},
            span({}, "What is wrong"),
            select({"name": "reason", "required": True}, options),
        ),
        label(
            {},
            span({}, "Tell us more"),
            textarea(
                {
                    "name": "explanation",
                    "rows": "5",
                    "maxlength": str(EXPLANATION_MAX),
                    "required": True,
                },
                sent.explanation,
            ),
        ),
    ]


def _form(view: _View, offered: MayReturn) -> list[Child]:
    fields: list[Child] = []
    match view.way:
        case "withdraw":
            confirm = "Confirm withdrawal"
            then = (
                "You do not have to say why. Your order page then says whether you keep"
                " the goods or send them back, and gives you the label."
            )
        case "claim":
            confirm = "Send"
            fields = _claim_fields(view.sent)
            then = (
                f"{view.merchant_name} answers within 3 days, or else we do. Your order"
                " page shows the answer."
            )
    return [
        p({"class": "notice", "role": "alert"}, view.refused) if view.refused else None,
        ul(
            {},
            li({}, f"Order: {order_public_id(view.order_id)}"),
            li({}, f"Name: {view.buyer.name}"),
            li({}, f"Email: {view.buyer.email}"),
        ),
        form(
            {
                "class": "ask",
                "method": "post",
                "action": f"/o/{view.token}/{view.way}",
            },
            input_(
                {"type": "hidden", "name": "number", "value": str(view.sent.number)}
            ),
            _units(view, offered),
            fields,
            p({}, then),
            button({"type": "submit"}, confirm),
        ),
    ]


def _render(view: _View) -> Html:
    shown: list[Child]
    match view.offered:
        case MayReturn():
            shown = _form(view, view.offered)
        case NotReturnable(reason=reason):
            shown = [
                p(
                    {"class": "notice", "role": "alert"},
                    _refusal(reason, view.merchant_name),
                )
            ]
    title = _title(view.way)
    return document(
        html(
            {"lang": "en"},
            buyer_head(f"{title} · {view.merchant_name}"),
            body(
                {},
                header({}, h1({}, view.merchant_name)),
                main(
                    {},
                    section({"class": "returns"}, h2({}, title), shown),
                    p({}, a({"href": f"/o/{view.token}"}, "Back to your order")),
                ),
                buyer_footer(view.merchant_name),
            ),
        )
    )


# --- handlers -----------------------------------------------------------------


def _reason_of(way: Way) -> ReturnReason:
    """Both claims are offered alike."""
    match way:
        case "withdraw":
            return RefundReason.WITHDRAWAL
        case "claim":
            return RefundReason.DEFECTIVE


def _first_shown(way: Way, number: int, offered: MayReturn | NotReturnable) -> _Sent:
    """A withdrawal is of everything unless the buyer says less. A claim names what it
    is about."""
    units: dict[int, str] = {}
    match offered:
        case MayReturn(free=free):
            for part in free:
                units[part.line] = str(part.quantity) if way == "withdraw" else "0"
        case NotReturnable():
            pass
    reason = RefundReason.WITHDRAWAL if way == "withdraw" else None
    return _Sent(number=number, reason=reason, explanation="", units=units)


async def _next_number(conn: Connection, order_id: OrderId) -> int:
    return len(await order_returns(conn, order_id)) + 1


async def _view(
    conn: Connection,
    order: Order,
    way: Way,
    sent: _Sent | None,
    refused: str | None,
    now: datetime,
) -> _View:
    """The form as it can be sent now, with what the buyer filled in before."""
    seller = await read_merchant(conn, order.merchant_id)
    assert seller is not None, order.id  # the order's foreign keys
    session = await session_by_id(conn, order.session_id)
    assert session is not None, order.id
    buyer = await read_address(conn, order.address_id)
    assert buyer is not None, order.id
    offered = await may_return(conn, order, _reason_of(way), now)
    number = await _next_number(conn, order.id)
    shown = _first_shown(way, number, offered)
    if sent is not None:
        shown = _Sent(
            number=number,
            reason=sent.reason,
            explanation=sent.explanation,
            units=sent.units,
        )
    return _View(
        token=order.buyer_token,
        order_id=order.id,
        merchant_name=seller.display_name,
        buyer=buyer,
        sold=session.lines,
        way=way,
        offered=offered,
        sent=shown,
        refused=refused,
    )


async def return_page(
    request: Request,
    way: Way,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
) -> Response:
    """The question. Where nothing can be asked, the order page says why itself."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        order = await order_by_token(conn, request.path_params["token"])
        if order is None:
            return not_found()
        view = await _view(conn, order, way, None, None, now)
    match view.offered:
        case MayReturn():
            return HTMLResponse(_render(view).markup, headers=WITH_FORM)
        case NotReturnable():
            return RedirectResponse(
                f"/o/{order.buyer_token}", status_code=303, headers=PRIVATE
            )


async def _same_as_made(
    conn: Connection,
    before: AskedBefore,
    sent: _Sent,
    units: tuple[ReturnUnits, ...],
    now: datetime,
) -> bool:
    made = await one_return(conn, before.made.id, now)
    assert made is not None, before.made.id  # nothing deletes a return
    return (
        made.reason == sent.reason
        and made.explanation == sent.explanation
        and made.units == units
    )


async def post_return(
    request: Request,
    way: Way,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """The same form sent twice makes one return. Another one that names the same number
    was filled in beside it: its buyer reads so, and sends it again."""
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403, headers=PRIVATE)
    fields = await read_form(request, dict[str, str])
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        named = await order_by_token(conn, request.path_params["token"])
        if named is None:
            return not_found()
        session = await session_by_id(conn, named.session_id)
        assert session is not None, named.id  # its foreign key
        sent = None if fields is None else _read(way, fields, len(session.lines))
        if sent is None:
            return Response("bad form", status_code=400, headers=PRIVATE)
        order = await lock_order(conn, named.id)
        assert order is not None, named.id  # nothing deletes an order
        units = _wanted(sent)
        if units is None:
            refused = "Give each number of items in digits."
        elif sent.reason is None:
            refused = "Choose what is wrong with the goods."
        else:
            asked = await ask_return(
                conn,
                order,
                sent.number,
                sent.reason,
                sent.explanation,
                units,
                settings.environment,
                BUYER,
                now,
                rng,
            )
            match asked:
                case ReturnAsked():
                    refused = None
                case AskedBefore(made=made):
                    refused = None
                    if not await _same_as_made(conn, asked, sent, units, now):
                        refused = (
                            f"You asked for return {made.number} meanwhile: your order"
                            " page shows it. Check this one and send it again."
                        )
                case NotReturnable(reason=reason):
                    seller = await read_merchant(conn, order.merchant_id)
                    assert seller is not None, order.id  # its foreign key
                    refused = _refusal(reason, seller.display_name)
        if refused is None:
            return RedirectResponse(
                f"/o/{order.buyer_token}", status_code=303, headers=PRIVATE
            )
        view = await _view(conn, order, way, sent, refused, now)
    return HTMLResponse(_render(view).markup, status_code=409, headers=WITH_FORM)


async def label_route(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    """The label of the token's own order's return, while a parcel may leave with it."""
    number = _digits(request.path_params["number"], NUMBER_DIGITS)
    if number is None:
        return not_found()
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        order = await order_by_token(conn, request.path_params["token"])
        if order is None:
            return not_found()
        found = await return_label(conn, order.id, number)
    if found is None:
        return not_found()
    return pdf_response(found.body, f"return-{number}")
