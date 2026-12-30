"""Two-factor staff sign-in (docs/design-sign-in.md §6):

    GET  /staff/sign-in              where to send an email code
    POST /staff/sign-in              {"email", "next"}: leads to the code's page
    GET  /staff/sign-in/{code_id}    email code + authenticator app code
    POST /staff/sign-in/{code_id}    {"code", "totp", "next"}: signs in
    POST /staff/sign-out             ends the staff session

No answer says whether an address is enrolled staff. The email leaves after the
answer, so its timing says nothing either."""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from urllib.parse import urlencode

import msgspec
from email_kit.address import EmailAddress, parse_address
from email_kit.smtp import RenderedEmail
from html_builder import (
    Child,
    a,
    body,
    button,
    div,
    document,
    form,
    h1,
    head,
    header,
    hidden,
    html,
    input_,
    label,
    link,
    main,
    meta,
    p,
    span,
    title,
)
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.config import Environment, Settings
from mor.db.connect import Connection, connect
from mor.emails import SendEmail
from mor.ids import ActorId, StaffSignInCodeId
from mor.people.records import Person
from mor.staff.signing_in import (
    STAFF_CODE_LIFETIME,
    STAFF_SESSION_LIFETIME,
    answer_staff_code,
    ask_staff_code,
    new_staff_code_id,
    staff_sign_out,
    staff_signed_in,
)
from mor.web.forms import posted_form
from mor.web.staff_layout import static_url


STAFF_SIGN_IN = "/staff/sign-in"
STAFF_SIGN_OUT = "/staff/sign-out"
STAFF_HOME = "/staff/merchants"
DEV_STAFF_ACTOR = Actor(ActorKind.STAFF, ActorId("dev"))
MINUTES = int(STAFF_CODE_LIFETIME.total_seconds()) // 60


class StaffEmailForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    email: Annotated[str, Meta(max_length=300)] = ""
    next: Annotated[str, Meta(max_length=300)] = ""


class StaffCodeForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    code: Annotated[str, Meta(max_length=50)] = ""
    totp: Annotated[str, Meta(max_length=50)] = ""
    next: Annotated[str, Meta(max_length=300)] = ""


class StaffSignOutForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    pass


@dataclass(frozen=True)
class StaffVisitor:
    """Someone allowed into `/staff/*` and the `/_fake/` control panel."""

    person: Person | None
    actor: Actor


# --- cookie and session --------------------------------------------------------------


def _is_secure(settings: Settings) -> bool:
    return (
        settings.self_url.startswith("https://")
        or settings.environment == Environment.PROD
    )


def staff_cookie_name(settings: Settings) -> str:
    return "__Host-staff" if _is_secure(settings) else "staff"


def _keep_session(response: Response, settings: Settings, token: str) -> None:
    response.set_cookie(
        staff_cookie_name(settings),
        token,
        max_age=int(STAFF_SESSION_LIFETIME.total_seconds()),
        path="/",
        secure=_is_secure(settings),
        httponly=True,
        samesite="lax",
    )


async def signed_in_staff(
    conn: Connection, request: Request, settings: Settings, now: datetime
) -> Person | None:
    token = request.cookies.get(staff_cookie_name(settings))
    return None if token is None else await staff_signed_in(conn, token, now)


def _safe_next(raw: str) -> str:
    """A destination after sign-in: only our own `/staff/` or `/_fake/` pages."""
    if raw.startswith("//") or "\r" in raw or "\n" in raw:
        return STAFF_HOME
    if raw.startswith(STAFF_SIGN_IN) or raw.startswith(STAFF_SIGN_OUT):
        return STAFF_HOME
    if raw.startswith("/staff/") or raw == "/_fake/" or raw.startswith("/_fake/"):
        return raw
    return STAFF_HOME


def _sign_in_redirect(request: Request) -> Response:
    wanted = request.url.path
    if request.url.query:
        wanted = f"{wanted}?{request.url.query}"
    dest = _safe_next(wanted)
    if dest != STAFF_HOME:
        return RedirectResponse(
            f"{STAFF_SIGN_IN}?{urlencode({'next': dest})}", status_code=303
        )
    return RedirectResponse(STAFF_SIGN_IN, status_code=303)


async def staff_visitor(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
) -> StaffVisitor | Response:
    """Verify staff access on every `/staff/*` and `/_fake/` control panel request."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        person = await signed_in_staff(conn, request, settings, now)
    if person is not None:
        return StaffVisitor(
            person=person, actor=Actor(ActorKind.STAFF, ActorId(str(person.id)))
        )
    if not settings.staff_sign_in_required:
        return StaffVisitor(person=None, actor=DEV_STAFF_ACTOR)
    if request.method == "POST":
        return Response("staff sign-in required", status_code=403)
    return _sign_in_redirect(request)


# --- pages ---------------------------------------------------------------------------


def _auth_page(heading: str, status: int, *content: Child) -> Response:
    page = html(
        {"lang": "en"},
        head(
            {},
            meta({"charset": "utf-8"}),
            meta(
                {"name": "viewport", "content": "width=device-width, initial-scale=1"}
            ),
            title({}, f"{heading} · Staff"),
            link({"rel": "stylesheet", "href": static_url("css/staff.css")}),
            link(
                {
                    "rel": "icon",
                    "href": static_url("staff.svg"),
                    "type": "image/svg+xml",
                }
            ),
        ),
        body(
            {},
            header({"class": "top"}, span({"class": "brand"}, "MoR staff")),
            main({}, h1({}, heading), content),
        ),
    )
    return HTMLResponse(
        document(page).markup,
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def _alert(words: str | None) -> Child:
    if words is None:
        return None
    return p({"class": "notice bad", "role": "alert"}, words)


def _email_page(typed: str, next_path: str, refused: str | None) -> Response:
    return _auth_page(
        "Staff sign in",
        200 if refused is None else 422,
        _alert(refused),
        p(
            {},
            "We send a 6-digit code to your email address. You will also need your"
            " authenticator app.",
        ),
        form(
            {"method": "post", "action": STAFF_SIGN_IN},
            hidden("next", next_path),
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


def _code_page(
    code_id: StaffSignInCodeId, next_path: str, refused: str | None
) -> Response:
    return _auth_page(
        "Enter your codes",
        200 if refused is None else 422,
        _alert(refused),
        p(
            {},
            "If your address is enrolled for staff access, a 6-digit code is on its"
            f" way by email. It works for {MINUTES} minutes, on this page alone.",
        ),
        form(
            {"method": "post", "action": f"{STAFF_SIGN_IN}/{code_id}"},
            hidden("next", next_path),
            label(
                {"class": "field"},
                span({}, "Email code (six digits)"),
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
            label(
                {"class": "field"},
                span({}, "Authenticator app code (six digits)"),
                input_(
                    {
                        "type": "text",
                        "name": "totp",
                        "inputmode": "numeric",
                        "autocomplete": "one-time-code",
                        "maxlength": 20,
                        "required": True,
                    }
                ),
            ),
            button({"type": "submit"}, "Sign in"),
        ),
        p({}, a({"href": STAFF_SIGN_IN}, "Ask for another code")),
    )


def _parse_code_id(request: Request) -> StaffSignInCodeId | None:
    try:
        return StaffSignInCodeId(uuid.UUID(request.path_params["code_id"]))
    except ValueError:
        return None


async def page(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    next_path = _safe_next(request.query_params.get("next", ""))
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        person = await signed_in_staff(conn, request, settings, now)
    if person is not None:
        return RedirectResponse(next_path, status_code=303)
    return _email_page("", next_path, None)


def code_page(request: Request) -> Response:
    code_id = _parse_code_id(request)
    if code_id is None:
        return RedirectResponse(STAFF_SIGN_IN, status_code=303)
    next_path = _safe_next(request.query_params.get("next", ""))
    return _code_page(code_id, next_path, None)


# --- email ---------------------------------------------------------------------------


def _code_email(code: str) -> RenderedEmail:
    lines = (
        f"Your staff sign-in code is {code}.",
        f"It works for {MINUTES} minutes, on the page where you asked for it.",
        "Give it to nobody. If you did not ask for it, you need to do nothing.",
    )
    paragraphs: list[Child] = []
    for line in lines:
        paragraphs.append(p({}, line))
    return RenderedEmail(
        text="\n\n".join(lines),
        html=document(
            html(
                {"lang": "en"},
                head({}, meta({"charset": "utf-8"}), title({}, "Your staff code")),
                body({}, div({}, paragraphs)),
            )
        ),
    )


async def _send_code(
    send_email: SendEmail, email: EmailAddress, code: str, now: datetime
) -> None:
    failed = await send_email(email, "Your staff sign-in code", _code_email(code), now)
    if failed is not None:
        print(f"staff sign-in code not sent: {failed.kind}", flush=True)


# --- forms ---------------------------------------------------------------------------


async def post_email(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    send_email: SendEmail,
    now: datetime,
    rng: random.Random,
) -> Response:
    sent = await posted_form(request, StaffEmailForm)
    if isinstance(sent, Response):
        return sent
    next_path = _safe_next(sent.next)
    email = parse_address(sent.email)
    if email is None:
        return _email_page(
            sent.email, next_path, "That is not one email address: check it."
        )
    code_id = new_staff_code_id(now, rng)
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        code = await ask_staff_code(conn, code_id, email, now, rng)
    background = None
    if code is not None:
        background = BackgroundTask(_send_code, send_email, email, code, now)
    dest = f"{STAFF_SIGN_IN}/{code_id}"
    if next_path != STAFF_HOME:
        dest = f"{dest}?{urlencode({'next': next_path})}"
    return RedirectResponse(dest, status_code=303, background=background)


async def post_code(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    code_id = _parse_code_id(request)
    if code_id is None:
        return RedirectResponse(STAFF_SIGN_IN, status_code=303)
    sent = await posted_form(request, StaffCodeForm)
    if isinstance(sent, Response):
        return sent
    next_path = _safe_next(sent.next)
    typed_email_code = "".join(sent.code.split())
    typed_totp = "".join(sent.totp.split())
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        token = await answer_staff_code(
            conn,
            settings.secret_keys,
            code_id,
            typed_email_code,
            typed_totp,
            now,
            rng,
        )
    if token is None:
        return _code_page(
            code_id,
            next_path,
            "That is not right, or the code does not work any more. Check both codes,"
            " or ask for another email code.",
        )
    response = RedirectResponse(next_path, status_code=303)
    _keep_session(response, settings, token)
    return response


async def post_sign_out(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    sent = await posted_form(request, StaffSignOutForm)
    if isinstance(sent, Response):
        return sent
    token = request.cookies.get(staff_cookie_name(settings))
    if token is not None:
        async with (
            await connect(
                settings.database_url, open_connection=open_connection
            ) as conn,
            transaction(conn),
        ):
            await staff_sign_out(conn, token)
    response = RedirectResponse(STAFF_SIGN_IN, status_code=303)
    response.delete_cookie(
        staff_cookie_name(settings),
        path="/",
        secure=_is_secure(settings),
        httponly=True,
        samesite="lax",
    )
    return response
