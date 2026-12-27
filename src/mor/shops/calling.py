"""One call to a shop platform, and what every platform's answers share. What a status
means below 500 is the platform's own, so its module says it."""

import asyncio

import httpx2
from conventions_core import json_utils

from mor.ids import ShopItemId, ShopVariantId
from mor.shops.port import ShopVariant
from mor.shops.records import ShopApp
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


async def answer_to(
    http: httpx2.AsyncClient, app: ShopApp, request: httpx2.Request
) -> httpx2.Response | Unavailable | OutcomeUnknown:
    """Any answer but a failure of the platform's own:

    - connection refused or no such host: `Unavailable`, it never left;
    - a timeout (bounded by the app's), a dropped connection or a 5xx:
      `OutcomeUnknown`."""
    try:
        async with asyncio.timeout(app.timeout.total_seconds()):
            response = await http.send(request)
    except httpx2.ConnectError as error:
        return Unavailable(repr(error))
    except (httpx2.TransportError, TimeoutError) as error:
        return OutcomeUnknown(repr(error))
    if response.status_code >= 500:
        return OutcomeUnknown(f"status {response.status_code}")
    return response


def object_of(body: bytes) -> dict[str, object] | UndecodableBody:
    try:
        answer = json_utils.loads(body)
    except ValueError as error:
        return UndecodableBody(str(error))
    if not json_utils.is_object(answer):
        return UndecodableBody("not an object")
    return answer


def given_twice(variants: list[ShopVariant]) -> UndecodableBody | None:
    """Our tables hold a variant once, and an item once."""
    known: set[ShopVariantId] = set()
    items: set[ShopItemId] = set()
    for variant in variants:
        if variant.platform_variant_id in known:
            return UndecodableBody(f"{variant.platform_variant_id} twice")
        if variant.platform_item_id in items:
            return UndecodableBody(f"{variant.platform_item_id} twice")
        known.add(variant.platform_variant_id)
        items.add(variant.platform_item_id)
    return None
