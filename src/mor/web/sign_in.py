"""How a merchant signs in to us (docs/design-sign-in.md):

    GET  /sign-in              where to send a code
    POST /sign-in              {"email"}: leads to the code's page, known or not
    GET  /sign-in/{code_id}    where the code goes
    POST /sign-in/{code_id}    {"code"}: signs in
    POST /sign-out
    GET  /merchant             the merchants whose pages this person has, by shop

Those pages are in `mor.web.shop_pages`, and who may open them in
`mor.web.shop_session`.

No answer says whether we know an address. The email leaves after the answer, so how
long that took does not say it either."""

import random
import uuid
from datetime import datetime
from typing import Annotated

import msgspec
from email_kit.address import EmailAddress, parse_address
from email_kit.smtp import RenderedEmail
from html_builder import (
    Child,
    Html,
    a,
    body,
    button,
    div,
    document,
    form,
    h1,
    head,
    html,
    input_,
    label,
    li,
    main,
    meta,
    p,
    span,
    strong,
    title,
    ul,
)
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.config import Environment, Settings
from mor.db.connect import Connection, connect
from mor.emails import SendEmail
from mor.ids import PublicMerchantId, PublicShopId, SignInCodeId
from mor.people.access import MerchantOpen, merchants_of
from mor.people.records import Person
from mor.people.signing_in import (
    CODE_LIFETIME,
    SESSION_LIFETIME,
    answer_code,
    ask_code,
    new_code_id,
    person_signed_in,
    sign_out,
)
from mor.public_ids import merchant_public_id, shop_public_id
from mor.shops.comparing import ComparedShop, compared_shops
from mor.shops.records import ConnectionState
from mor.web.forms import posted_form
from mor.web.shop_layout import HOME, SIGN_IN, shop_document


MINUTES = int(CODE_LIFETIME.total_seconds()) // 60


class EmailForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    # `read_form` leaves an empty field out.
    email: Annotated[str, Meta(max_length=300)] = ""


class CodeForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    code: Annotated[str, Meta(max_length=50)] = ""


class SignOutForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    pass


# --- the cookie ----------------------------------------------------------------------


def _is_secure(settings: Settings) -> bool:
    return (
        settings.self_url.startswith("https://")
        or settings.environment == Environment.PROD
    )


def cookie_name(settings: Settings) -> str:
    # The prefix keeps a storefront's host from setting one for the domain it may
    # share with ours. It needs https, which only prod has.
    return "__Host-session" if _is_secure(settings) else "session"


def _keep_session(response: Response, settings: Settings, token: str) -> None:
    """Strictly needed to sign in, so it asks for no consent."""
    response.set_cookie(
        cookie_name(settings),
        token,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        path="/",
        secure=_is_secure(settings),
        httponly=True,
        samesite="lax",
    )


async def signed_in(
    conn: Connection, request: Request, settings: Settings, now: datetime
) -> Person | None:
    token = request.cookies.get(cookie_name(settings))
    return None if token is None else await person_signed_in(conn, token, now)


# --- the pages -----------------------------------------------------------------------


def _page(heading: str, status: int, *content: Child) -> Response:
    shown = shop_document(heading, [], {}, main({}, h1({}, heading), content))
    return HTMLResponse(
        shown.markup, status_code=status, headers={"Cache-Control": "no-store"}
    )


def _alert(words: str | None) -> Child:
    if words is None:
        return None
    return p({"class": "notice bad", "role": "alert"}, words)


def _email_page(typed: str, refused: str | None) -> Response:
    return _page(
        "Sign in",
        200 if refused is None else 422,
        _alert(refused),
        p({}, "We send a code to your email address. You need no password."),
        form(
            {"method": "post", "action": SIGN_IN},
            label(
                {"class": "field"},
                span({}, "Email address"),
                input_(
                    {
                        "type": "email",
                        "name": "email",
                        "value": typed,
                        "autocomplete": "email",
                        "required": True,
                    }
                ),
            ),
            button({"type": "submit"}, "Send me a code"),
        ),
    )


def _code_page(code_id: SignInCodeId, refused: str | None) -> Response:
    return _page(
        "Enter your code",
        200 if refused is None else 422,
        _alert(refused),
        p(
            {},
            "If your address can sign in here, a code is on its way to it. It works for"
            f" {MINUTES} minutes, on this page alone.",
        ),
        form(
            {"method": "post", "action": f"{SIGN_IN}/{code_id}"},
            label(
                {"class": "field"},
                span({}, "Code of six digits"),
                input_(
                    {
                        "type": "text",
                        "name": "code",
                        "inputmode": "numeric",
                        "autocomplete": "one-time-code",
                        "maxlength": 20,
                        "required": True,
                    }
                ),
            ),
            button({"type": "submit"}, "Sign in"),
        ),
        p({}, a({"href": SIGN_IN}, "Ask for another code")),
    )


def _parse_code_id(request: Request) -> SignInCodeId | None:
    try:
        return SignInCodeId(uuid.UUID(request.path_params["code_id"]))
    except ValueError:
        return None


async def page(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        person = await signed_in(conn, request, settings, now)
    if person is not None:
        return RedirectResponse(HOME, status_code=303)
    return _email_page("", None)


def code_page(request: Request) -> Response:
    code_id = _parse_code_id(request)
    if code_id is None:
        return RedirectResponse(SIGN_IN, status_code=303)
    return _code_page(code_id, None)


# --- the email -----------------------------------------------------------------------


def _code_email(code: str) -> RenderedEmail:
    lines = (
        f"Your code to sign in is {code}.",
        f"It works for {MINUTES} minutes, on the page where you asked for it.",
        "Give it to nobody, us included. If you did not ask for it, you need to do"
        " nothing.",
    )
    paragraphs: list[Child] = []
    for line in lines:
        paragraphs.append(p({}, line))
    return RenderedEmail(
        text="\n\n".join(lines),
        html=document(
            html(
                {"lang": "en"},
                head({}, meta({"charset": "utf-8"}), title({}, "Your code")),
                body({}, div({}, paragraphs)),
            )
        ),
    )


async def _send_code(
    send_email: SendEmail, email: EmailAddress, code: str, now: datetime
) -> None:
    failed = await send_email(email, "Your code to sign in", _code_email(code), now)
    if failed is not None:
        # The person asks for another one.
        print(f"sign-in code not sent: {failed.kind}", flush=True)


# --- the forms -----------------------------------------------------------------------


async def post_email(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    send_email: SendEmail,
    now: datetime,
    rng: random.Random,
) -> Response:
    sent = await posted_form(request, EmailForm)
    if isinstance(sent, Response):
        return sent
    email = parse_address(sent.email)
    if email is None:
        return _email_page(sent.email, "That is not one email address: check it.")
    code_id = new_code_id(now, rng)
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        code = await ask_code(conn, code_id, email, now, rng)
    background = None
    if code is not None:
        background = BackgroundTask(_send_code, send_email, email, code, now)
    return RedirectResponse(
        f"{SIGN_IN}/{code_id}", status_code=303, background=background
    )


async def post_code(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    code_id = _parse_code_id(request)
    if code_id is None:
        return RedirectResponse(SIGN_IN, status_code=303)
    sent = await posted_form(request, CodeForm)
    if isinstance(sent, Response):
        return sent
    typed = "".join(sent.code.split())  # some mail programs show it in two halves
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        token = await answer_code(conn, code_id, typed, now, rng)
    if token is None:
        return _code_page(
            code_id,
            "That is not the code, or it does not work any more. Check it, or ask for"
            " another one.",
        )
    response = RedirectResponse(HOME, status_code=303)
    _keep_session(response, settings, token)
    return response


async def post_sign_out(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    sent = await posted_form(request, SignOutForm)
    if isinstance(sent, Response):
        return sent
    token = request.cookies.get(cookie_name(settings))
    if token is not None:
        async with (
            await connect(
                settings.database_url, open_connection=open_connection
            ) as conn,
            transaction(conn),
        ):
            await sign_out(conn, token)
    response = RedirectResponse(SIGN_IN, status_code=303)
    response.delete_cookie(
        cookie_name(settings),
        path="/",
        secure=_is_secure(settings),
        httponly=True,
        samesite="lax",
    )
    return response


# --- once signed in ------------------------------------------------------------------


def _first_page(place: PublicMerchantId | PublicShopId, words: str) -> Html:
    return a({"href": f"{HOME}/{place}/products"}, words)


def _merchant(seller: MerchantOpen, shops: list[ComparedShop]) -> Child:
    """Its pages are those of each of its shops, or its own if it never had one."""
    if not shops:
        return _first_page(merchant_public_id(seller.id), seller.display_name)
    items: list[Child] = []
    for shop in shops:
        match shop.state:
            case ConnectionState.CONNECTED | ConnectionState.NEEDS_RECONNECT:
                place = shop_public_id(shop.connection_id)
                items.append(li({}, _first_page(place, str(shop.shop_domain))))
            case ConnectionState.UNINSTALLED:
                gone = "not connected any more. Write to us to connect it again."
                items.append(li({}, f"{shop.shop_domain}: {gone}"))
    return [seller.display_name, ul({}, items)]


async def home(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        person = await signed_in(conn, request, settings, now)
        if person is None:
            return RedirectResponse(SIGN_IN, status_code=303)
        merchants = await merchants_of(conn, person.id)
        names: list[Child] = []
        for seller in merchants:
            shops = await compared_shops(conn, seller.id)
            names.append(li({}, _merchant(seller, shops)))
    listed: Child = p(
        {"class": "notice warn"},
        "You have no merchant's pages any more. Ask the merchant, or write to us.",
    )
    if names:
        listed = ul({}, names)
    return _page(
        "Your merchants",
        200,
        p({}, "Signed in as ", strong({}, person.email), "."),
        listed,
        form(
            {"method": "post", "action": "/sign-out"},
            button({"type": "submit", "class": "quiet"}, "Sign out"),
        ),
    )
