"""Who may sign in to us as a merchant (docs/design-sign-in.md §1, §5), for one of them.
A shop's admin has no such page, as its platform says who opens our app there:

    GET  /merchant/{place}/people
    POST /merchant/{place}/people          {"email"}: may sign in as it
    POST /merchant/{place}/people/end      {"person"}: may not any more

Nobody removes themselves, so whoever removes others stays, and a merchant that has
someone keeps someone. Written under the merchant's lock, where `read_entering` asks
again whether the sender still has access: of two who remove each other at once, one
stays."""

import random
from datetime import datetime
from typing import Annotated

import msgspec
from conventions_core.dates import nato_minute
from email_kit.address import parse_address
from html_builder import (
    Child,
    button,
    form,
    h2,
    hidden,
    input_,
    p,
    section,
    strong,
    td,
    tr,
)
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import Response

from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.ids import PersonId
from mor.people.access import (
    AccessEnded,
    AccessGiven,
    HasAccess,
    HasNoAccess,
    end_access,
    give_access,
    people_of,
)
from mor.people.records import Person, PersonWithAccess
from mor.web.shop_html import (
    Said,
    View,
    base_in,
    field,
    framed,
    one_button,
    text_in,
    typed_in,
)
from mor.web.shop_layout import SIGN_IN
from mor.web.shop_pages import UNREADABLE, NotRead, lead_to, read_entering, view_of
from mor.web.shop_session import Visitor, visitor_of
from mor.web.staff_layout import grid


NO_ADDRESS = "Not added: that is not one email address. Check it."
NOT_YOURSELF = "Not removed: you cannot remove yourself. Ask a colleague to."


class PersonForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    # `read_form` leaves an empty field out.
    email: Annotated[str, Meta(max_length=300)] = ""


class PersonEndForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    person: PersonId


def _people_page(
    view: View, asking: Person, people: list[PersonWithAccess], sign_in_address: str
) -> Response:
    rows: list[Child] = []
    for each in people:
        end: Child = "You"
        if each.id != asking.id:
            end = one_button(
                f"{base_in(view)}/people/end",
                "Remove",
                f"Remove {each.email}",
                hidden("person", str(each.id)),
            )
        rows.append(
            tr({}, td({}, each.email), td({}, nato_minute(each.since)), td({}, end))
        )
    return framed(
        view,
        "People",
        "people",
        p(
            {},
            "Everyone here sees and changes all of these pages, for each of your shops,"
            " and can add and remove others.",
        ),
        grid(("Email address", "Since", "Remove"), rows),
        section(
            {},
            h2({}, "Add a colleague"),
            form(
                {"method": "post", "action": f"{base_in(view)}/people"},
                field(
                    "Email address",
                    input_(
                        {
                            "type": "email",
                            "name": "email",
                            "maxlength": 254,
                            "required": True,
                            "value": text_in(typed_in(view, "people"), "email"),
                        }
                    ),
                    "We send a code to it each time your colleague signs in.",
                ),
                button({"type": "submit"}, "Add"),
            ),
            p({}, "Your colleague signs in at ", strong({}, sign_in_address), "."),
        ),
    )


def _asking(visitor: Visitor) -> Person:
    assert visitor.person is not None, "the route table has these pages at /merchant"
    return visitor.person


async def _show(
    conn: Connection,
    request: Request,
    visitor: Visitor,
    settings: Settings,
    refused: str | None,
) -> Response:
    people = await people_of(conn, visitor.seller.id)
    view = await view_of(conn, request, visitor, refused)
    address = f"{settings.self_url}{SIGN_IN}"
    return _people_page(view, _asking(visitor), people, address)


async def page(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        return await _show(conn, request, visitor, settings, None)


async def post_person(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, PersonForm, settings, now)
        if isinstance(entering, Response):
            return entering
        if isinstance(entering, NotRead):
            return await _show(conn, request, entering.visitor, settings, NO_ADDRESS)
        email = parse_address(entering.sent.email)
        if email is None:
            return await _show(conn, request, entering.visitor, settings, NO_ADDRESS)
        given = await give_access(
            conn, entering.entry.merchant_id, email, entering.actor, now, rng
        )
    match given:
        case AccessGiven():
            return lead_to(entering.visitor, "people", Said.PERSON_ADDED)
        case HasAccess():
            return lead_to(entering.visitor, "people", Said.PERSON_ADDED_BEFORE)


async def post_person_end(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, PersonEndForm, settings, now)
        if isinstance(entering, Response):
            return entering
        visitor = entering.visitor
        if isinstance(entering, NotRead):
            return await _show(conn, request, visitor, settings, UNREADABLE)
        if entering.sent.person == _asking(visitor).id:
            return await _show(conn, request, visitor, settings, NOT_YOURSELF)
        ended = await end_access(
            conn, entering.entry.merchant_id, entering.sent.person, entering.actor, now
        )
    match ended:
        case AccessEnded():
            return lead_to(visitor, "people", Said.PERSON_REMOVED)
        case HasNoAccess():
            return lead_to(visitor, "people", Said.PERSON_GONE)
