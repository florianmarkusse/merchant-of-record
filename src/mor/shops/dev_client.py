"""Client for the fake shop platform (mor.dev_vendors.shop), shaped like any real
platform module: our records in, our result union out, never our database.

How a call ends:
- connection refused or no such host: `Unavailable`, it never left;
- a timeout (bounded by the app's timeout), a dropped connection or a 5xx:
  `OutcomeUnknown`;
- 401: `AccessRefused`;
- anything else it does not document: `UndecodableBody`.

A session is a JWT signed with the app's client secret (HS256), and a request for a
token in `signed_key` one signed with the app's own key (RS256), as Shopify's are. A
webhook is signed with HMAC-SHA256 over the raw body under the client secret.
"""

import asyncio
import random
import re
from collections.abc import Mapping
from datetime import datetime, timedelta

import httpx2
from conventions_core import json_utils
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import OctKey, RSAKey

from mor.ids import CountryCode, ShopDomain, ShopPersonId, ShopTopic, new_uuid7
from mor.shops.port import (
    AccessGranted,
    AccessRefused,
    AccessRequest,
    AccessResult,
    NoticeKind,
    ProfileResult,
    RefreshRequest,
    SessionRefused,
    SessionRequest,
    ShopProfile,
    SignedRequest,
    WebhookHeaders,
    parse_shop_domain,
)
from mor.shops.records import OpenedShop, ShopApp
from mor.vendor_failures import (
    CallFailure,
    OutcomeUnknown,
    Unavailable,
    UndecodableBody,
)
from mor.vendor_inbox import hmac_sha256_signed


HEADERS = WebhookHeaders(
    signature_header="Shop-Signature",
    shop_header="Shop-Domain",
    topic_header="Shop-Topic",
    delivery_header="Shop-Delivery-Id",
)
ASSERTION_LASTS = timedelta(minutes=1)
COUNTRY = re.compile(r"[A-Z]{2}")


def _shop_url(app: ShopApp, shop_domain: ShopDomain) -> str:
    return f"{app.base_url}/{shop_domain}"


def read_session(
    app: ShopApp, session_token: str, now: datetime
) -> OpenedShop | SessionRefused:
    checks = jwt.JWTClaimsRegistry(
        now=int(now.timestamp()),
        aud={"essential": True, "value": str(app.client_id)},
        exp={"essential": True},
        nbf={"essential": True},
    )
    try:
        token = jwt.decode(
            session_token, OctKey.import_key(app.client_secret), algorithms=["HS256"]
        )
        checks.validate(token.claims)
    except (JoseError, ValueError) as error:
        return SessionRefused(type(error).__name__)
    shop, person = token.claims.get("dest"), token.claims.get("sub")
    if not isinstance(shop, str) or not isinstance(person, str):
        return SessionRefused("no `dest` or `sub`")
    shop_domain = parse_shop_domain(shop)
    if shop_domain is None:
        return SessionRefused("`dest` is no shop's address")
    return OpenedShop(shop_domain, ShopPersonId(person))


def sign_request(
    app: ShopApp, shop_domain: ShopDomain, now: datetime, rng: random.Random
) -> SignedRequest:
    """A new one for every try: the platform takes each `jti` once."""
    assert app.signing_key is not None, app.name  # `shop_app`'s CHECK
    issued = int(now.timestamp())
    assertion = jwt.encode(
        {"alg": "RS256", "kid": str(app.signing_key.key_id)},
        {
            "iss": str(app.client_id),
            "sub": str(app.client_id),
            "aud": f"{_shop_url(app, shop_domain)}/token",
            "iat": issued,
            "exp": issued + int(ASSERTION_LASTS.total_seconds()),
            "jti": str(new_uuid7(now, rng)),
        },
        RSAKey.import_key(app.signing_key.private_pem),
        algorithms=["RS256"],
    )
    return SignedRequest(assertion)


def _form(app: ShopApp, request: AccessRequest) -> dict[str, str]:
    match request:
        case SignedRequest(assertion=assertion):
            return {
                "grant_type": "client_credentials",
                "client_id": str(app.client_id),
                "client_assertion": assertion,
            }
        case RefreshRequest(refresh_token=refresh_token):
            return {
                "grant_type": "refresh_token",
                "client_id": str(app.client_id),
                "client_secret": app.client_secret,
                "refresh_token": refresh_token,
            }
        case SessionRequest(session_token=session_token):
            return {
                "grant_type": "token_exchange",
                "client_id": str(app.client_id),
                "client_secret": app.client_secret,
                "subject_token": session_token,
            }


async def _send(
    http: httpx2.AsyncClient,
    app: ShopApp,
    method: str,
    url: str,
    form: Mapping[str, str] | None,
    headers: Mapping[str, str],
) -> bytes | AccessRefused | CallFailure:
    """The body of a 200, or how the call ended otherwise."""
    try:
        async with asyncio.timeout(app.timeout.total_seconds()):
            response = await http.request(method, url, data=form, headers=headers)
    except httpx2.ConnectError as error:
        return Unavailable(repr(error))
    except (httpx2.TransportError, TimeoutError) as error:
        return OutcomeUnknown(repr(error))
    if response.status_code >= 500:
        return OutcomeUnknown(f"status {response.status_code}")
    if response.status_code == 401:
        return AccessRefused(response.text)
    if response.status_code != 200:
        return UndecodableBody(f"status {response.status_code}")
    return response.content


def _object(body: bytes) -> dict[str, object] | UndecodableBody:
    try:
        answer = json_utils.loads(body)
    except ValueError as error:
        return UndecodableBody(str(error))
    if not json_utils.is_object(answer):
        return UndecodableBody("not an object")
    return answer


async def ask_access(
    http: httpx2.AsyncClient,
    app: ShopApp,
    shop_domain: ShopDomain,
    request: AccessRequest,
) -> AccessResult:
    url = f"{_shop_url(app, shop_domain)}/token"
    body = await _send(http, app, "POST", url, _form(app, request), {})
    if not isinstance(body, bytes):
        return body
    answer = _object(body)
    if isinstance(answer, UndecodableBody):
        return answer
    token, seconds = answer.get("access_token"), answer.get("expires_in")
    if not isinstance(token, str) or token == "":
        return UndecodableBody("no access_token")
    if not isinstance(seconds, int) or seconds <= 0:
        return UndecodableBody(f"expires_in {seconds!r}")
    match request:
        case SignedRequest():
            refresh_token = None
        case RefreshRequest() | SessionRequest():
            refresh_token = answer.get("refresh_token")
            if not isinstance(refresh_token, str) or refresh_token == "":
                return UndecodableBody("no refresh_token")
    return AccessGranted(
        token=token,
        lasts=timedelta(seconds=seconds),
        refresh_token=refresh_token,
    )


async def read_shop(
    http: httpx2.AsyncClient, app: ShopApp, shop_domain: ShopDomain, access_token: str
) -> ProfileResult:
    body = await _send(
        http,
        app,
        "GET",
        f"{_shop_url(app, shop_domain)}/shop",
        None,
        {"Shop-Access-Token": access_token},
    )
    if not isinstance(body, bytes):
        return body
    answer = _object(body)
    if isinstance(answer, UndecodableBody):
        return answer
    name, country = answer.get("name"), answer.get("country")
    if not isinstance(name, str) or name.strip() == "":
        return UndecodableBody("a shop without a name")
    if not isinstance(country, str) or COUNTRY.fullmatch(country) is None:
        return UndecodableBody(f"country {country!r}")
    return ShopProfile(name, CountryCode(country))


def verify_webhook(app: ShopApp, body: bytes, signature: str | None) -> bool:
    return hmac_sha256_signed(app.client_secret, body, signature)


def notice_kind(topic: ShopTopic) -> NoticeKind:
    if topic == "app/uninstalled":
        return NoticeKind.UNINSTALLED
    return NoticeKind.OTHER
