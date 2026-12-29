"""What every shop platform's answers share."""

from conventions_core import json_utils

from mor.ids import ShopItemId, ShopVariantId
from mor.shops.port import ShopVariant
from mor.vendor_failures import UndecodableBody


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
