"""Client for our own shop extensions' order-copy endpoints (docs/design-in-shop.md §4).
Shared by every platform whose orders are copied by our extension (WooCommerce, and
Magento next): each passes its shop's base URL.

Wire contract (`BorderTabby-Write-Key` header):
    POST {base}/orders               200 {"order", "took_stock"} | 409 (too few left)
    POST {base}/orders/{id}/cancel   204 | 404 (already gone -> CopyCancelled)

401 or 403 with our own error code (`bordertabby_rest_unauthorized`): `AccessRefused`.
A firewall's or proxy's 403 without that code is `UndecodableBody`, so it does not
drop a good key."""

from datetime import timedelta
from urllib.parse import quote

import httpx2
import msgspec
from conventions_core import json_utils

from mor.ids import CountryCode, PublicOrderId, ShopOrderId, ShopVariantId
from mor.money.currency import Currency
from mor.shops import reading
from mor.shops.port import (
    AccessRefused,
    CancelCopyResult,
    CopyCancelled,
    CopyRefused,
    CopyRequest,
    CreateCopyResult,
    RateLimited,
    ShopOrder,
    TooFewLeft,
)
from mor.vendor_calls import answer_to
from mor.vendor_failures import CallFailure, UndecodableBody


WRITE_KEY_HEADER = "BorderTabby-Write-Key"
_UNAUTHORIZED_CODE = "bordertabby_rest_unauthorized"


class _LineOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    variant: ShopVariantId
    name: str
    quantity: int
    price_minor: int
    currency: Currency
    takes_stock: bool


class _ShippingOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    name: str
    line1: str
    line2: str | None
    city: str
    region: str | None
    postcode: str | None
    country: CountryCode


class _CreateOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    reference: str
    order_number: PublicOrderId
    ships_to: _ShippingOut
    lines: tuple[_LineOut, ...]


class _CancelOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    put_back: bool


class _OrderIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    order: ShopOrderId
    took_stock: bool


def _error_fields(body: bytes) -> dict[str, object]:
    """WordPress/extension error body: `code` is WP_Error's, `error` is our own."""
    try:
        return json_utils.object_or_empty(json_utils.loads(body))
    except ValueError:
        return {}


def _detail_of(response: httpx2.Response) -> str:
    parsed = _error_fields(response.content)
    for key in ("error", "message"):
        value = parsed.get(key)
        if isinstance(value, str) and value != "":
            return value
    return f"status {response.status_code}"


async def _send(
    http: httpx2.AsyncClient,
    timeout: timedelta,
    url: str,
    write_key: str,
    body: bytes,
) -> httpx2.Response | AccessRefused | RateLimited | CopyRefused | CallFailure:
    request = http.build_request(
        "POST",
        url,
        content=body,
        headers={
            WRITE_KEY_HEADER: write_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    response = await answer_to(http, timeout, request)
    if not isinstance(response, httpx2.Response):
        return response
    if response.status_code in (401, 403):
        code = _error_fields(response.content).get("code")
        if code == _UNAUTHORIZED_CODE:
            return AccessRefused(_UNAUTHORIZED_CODE)
        return UndecodableBody(f"status {response.status_code}")
    if response.status_code == 422:
        return CopyRefused(_detail_of(response))
    if response.status_code == 429:
        return RateLimited(reading.retry_after(response.headers.get("Retry-After")))
    return response


async def create_copy(
    http: httpx2.AsyncClient,
    timeout: timedelta,
    base_url: str,
    write_key: str,
    request: CopyRequest,
) -> CreateCopyResult:
    lines: list[_LineOut] = []
    for line in request.lines:
        lines.append(
            _LineOut(
                variant=line.platform_variant_id,
                name=line.name,
                quantity=line.quantity,
                price_minor=line.unit_price.amount_minor,
                currency=line.unit_price.currency,
                takes_stock=line.takes_stock,
            )
        )
    to = request.ships_to
    payload = _CreateOut(
        reference=request.reference,
        order_number=request.order_number,
        ships_to=_ShippingOut(
            name=to.name,
            line1=to.line1,
            line2=to.line2,
            city=to.city,
            region=to.region,
            postcode=to.postcode,
            country=to.country,
        ),
        lines=tuple(lines),
    )
    response = await _send(
        http,
        timeout,
        f"{base_url.rstrip('/')}/orders",
        write_key,
        msgspec.json.encode(payload),
    )
    if not isinstance(response, httpx2.Response):
        return response
    if response.status_code == 409:
        return TooFewLeft()
    if response.status_code != 200:
        return UndecodableBody(f"status {response.status_code}")
    try:
        made = msgspec.json.decode(response.content, type=_OrderIn)
    except msgspec.DecodeError as error:
        return UndecodableBody(f"order copy answer: {error}")
    if made.order == "":
        return UndecodableBody("empty order id")
    return ShopOrder(made.order, made.took_stock)


async def cancel_copy(
    http: httpx2.AsyncClient,
    timeout: timedelta,
    base_url: str,
    write_key: str,
    shop_order_id: ShopOrderId,
    *,
    put_back: bool,
) -> CancelCopyResult:
    named = quote(str(shop_order_id), safe="")
    response = await _send(
        http,
        timeout,
        f"{base_url.rstrip('/')}/orders/{named}/cancel",
        write_key,
        msgspec.json.encode(_CancelOut(put_back=put_back)),
    )
    if not isinstance(response, httpx2.Response):
        return response
    if response.status_code in (204, 404):
        return CopyCancelled()
    return UndecodableBody(f"status {response.status_code}")
