"""How a merchant is paid, on its staff Payouts page (docs/design-payouts.md §4): the
reserve we hold back, and the account it is paid to. Staff set both.

    POST /staff/payouts/{merchant_id}/terms
    POST /staff/payouts/{merchant_id}/destination

Each form carries the number its page showed, so a second click writes nothing.
"""

import random
from collections.abc import Collection
from datetime import datetime
from fractions import Fraction
from typing import Annotated
from urllib.parse import urlencode

import msgspec
from conventions_core.dates import nato_minute
from html_builder import (
    Child,
    Html,
    button,
    div,
    form,
    h2,
    input_,
    label,
    option,
    p,
    section,
    select,
    span,
)
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.db.connect import connect
from mor.ids import ActorId, MerchantId
from mor.money.currency import Currency
from mor.payouts.deciding import BPS
from mor.payouts.records import Destination, PayoutTerms
from mor.payouts.settings import (
    MOST_RESERVE_BPS,
    DestinationRefused,
    NewDestination,
    lock_payee,
    set_destination,
    set_payout_terms,
)
from mor.public_ids import merchant_public_id, parse_merchant_id
from mor.sealed import SecretKeys
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import percent_text


PERSON = Actor(ActorKind.STAFF, ActorId("staff_page"))
NO_SUCH_MERCHANT = "no such merchant"

type Number = Annotated[str, Meta(pattern=r"^[0-9]{1,6}$")]
type Words = Annotated[str, Meta(pattern=r"^[^\x00]*$", max_length=200)]


class TermsForm(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    number: Number  # the terms shown as the next
    reserve: Annotated[str, Meta(pattern=r"^[0-9]{1,2}(\.[0-9]{1,2})?$")]  # percent


class DestinationForm(
    msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True
):
    number: Number  # the destination shown as the next
    currency: Currency
    holder: Words = ""
    bank: Words = ""
    account_number: Words = ""


def merchant_address(merchant_id: MerchantId) -> str:
    return f"/staff/payouts/{merchant_public_id(merchant_id)}"


def _hidden_number(number: int) -> Html:
    return input_({"type": "hidden", "name": "number", "value": str(number)})


def _field(name: str, words: str, *, longest: int, hint: str = "") -> Html:
    return label(
        {"class": "field"},
        span({"class": "label"}, words),
        input_(
            {
                "type": "text",
                "name": name,
                "maxlength": str(longest),
                "autocomplete": "off",
                "required": True,
            }
        ),
        span({"class": "hint"}, hint) if hint else None,
    )


def _terms(merchant_id: MerchantId, terms: PayoutTerms | None) -> Html:
    stands = "Not set yet: nothing is paid out until it is."
    number = 1
    if terms is not None:
        number = terms.number + 1
        rate = percent_text(Fraction(terms.reserve_bps, BPS))
        stands = f"{rate} of what the newly paid orders add, held for 120 days."
    return section(
        {},
        h2({}, "Reserve"),
        p({}, stands),
        form(
            {
                "class": "order",
                "method": "post",
                "action": f"{merchant_address(merchant_id)}/terms",
            },
            _hidden_number(number),
            div(
                {"class": "fields"},
                _field("reserve", "Percent", longest=5, hint="0 to 10, such as 7.5"),
            ),
            p({}, button({"type": "submit"}, "Set the reserve")),
        ),
    )


def _destination(
    merchant_id: MerchantId,
    destination: Destination | None,
    currencies: Collection[Currency],
) -> Html:
    stands = "Not set yet: its monthly runs start with the first one."
    number = 1
    if destination is not None:
        number = destination.number + 1
        stands = (
            f"{destination.holder}, {destination.bank}, account ending in"
            f" {destination.last_four}, in {destination.currency.value}. Set"
            f" {nato_minute(destination.created_at)}."
        )
    if not currencies:
        return section(
            {},
            h2({}, "Paid to"),
            p({}, stands),
            p({"class": "muted"}, "We pay out in no currency yet."),
        )
    choices: list[Child] = []
    for currency in currencies:
        choices.append(option({"value": currency.value}, currency.value))
    return section(
        {},
        h2({}, "Paid to"),
        p({}, stands),
        form(
            {
                "class": "order",
                "method": "post",
                "action": f"{merchant_address(merchant_id)}/destination",
            },
            _hidden_number(number),
            div(
                {"class": "fields"},
                _field("holder", "Account holder", longest=200),
                _field("bank", "Bank", longest=200),
                _field("account_number", "Account number", longest=50),
                label(
                    {"class": "field"},
                    span({"class": "label"}, "Currency"),
                    select({"name": "currency"}, choices),
                ),
            ),
            p({}, button({"type": "submit"}, "Set the account")),
        ),
    )


def render_settings(
    merchant_id: MerchantId,
    terms: PayoutTerms | None,
    destination: Destination | None,
    currencies: Collection[Currency],
) -> list[Child]:
    return [
        _terms(merchant_id, terms),
        _destination(merchant_id, destination, currencies),
    ]


def _bps(percent: str) -> int:
    """Of what `TermsForm` let through."""
    whole, _, decimals = percent.partition(".")
    return int(whole) * 100 + int(decimals.ljust(2, "0"))


def _back(merchant_id: MerchantId, note: str) -> Response:
    return RedirectResponse(
        f"{merchant_address(merchant_id)}?{urlencode({'note': note})}", status_code=303
    )


def _refused_note(refused: DestinationRefused) -> str:
    match refused.reason:
        case "set_meanwhile":
            return "not set: another account was set meanwhile, see below"
        case "currency_not_paid":
            return "not set: we do not pay out in that currency"
        case "name_missing":
            return "not set: the account holder and the bank are both needed"
        case "bad_account_number":
            return "not set: an account number is 6 to 34 letters and digits"


async def post_terms(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    merchant_id = parse_merchant_id(request.path_params["merchant_id"])
    if merchant_id is None:
        return Response(NO_SUCH_MERCHANT, status_code=404)
    sent = await read_form(request, TermsForm)
    if sent is None:
        return _back(merchant_id, "not set: the reserve is a percentage, 0 to 10")
    reserve_bps = _bps(sent.reserve)
    if reserve_bps > MOST_RESERVE_BPS:
        return _back(merchant_id, "not set: the reserve is at most 10%")
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        payee = await lock_payee(conn, merchant_id)
        if payee is None:
            return Response(NO_SUCH_MERCHANT, status_code=404)
        was_set = await set_payout_terms(
            conn, payee, int(sent.number), reserve_bps, PERSON, now, rng
        )
    if not was_set:
        return _back(merchant_id, "not set: it was set meanwhile, see below")
    return _back(merchant_id, "the reserve is set, from the next payout on")


async def post_destination(
    request: Request,
    database_url: str,
    secret_keys: SecretKeys,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    merchant_id = parse_merchant_id(request.path_params["merchant_id"])
    if merchant_id is None:
        return Response(NO_SUCH_MERCHANT, status_code=404)
    sent = await read_form(request, DestinationForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        payee = await lock_payee(conn, merchant_id)
        if payee is None:
            return Response(NO_SUCH_MERCHANT, status_code=404)
        refused = await set_destination(
            conn,
            payee,
            int(sent.number),
            NewDestination(
                currency=sent.currency,
                holder=sent.holder,
                bank=sent.bank,
                account_number=sent.account_number,
            ),
            secret_keys,
            PERSON,
            now,
            rng,
        )
    if refused is not None:
        return _back(merchant_id, _refused_note(refused))
    return _back(merchant_id, "the account is set, for payouts from now on")
