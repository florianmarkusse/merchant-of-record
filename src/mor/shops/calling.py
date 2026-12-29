"""What every shop platform's answers share."""

from collections.abc import Sequence

from conventions_core import json_utils

from mor.ids import ShopItemId, ShopVariantId
from mor.shops.port import ShopPool, ShopVariant
from mor.vendor_failures import UndecodableBody


def object_of(body: bytes) -> dict[str, object] | UndecodableBody:
    try:
        answer = json_utils.loads(body)
    except ValueError as error:
        return UndecodableBody(str(error))
    if not json_utils.is_object(answer):
        return UndecodableBody("not an object")
    return answer


def ill_matched(
    variants: Sequence[ShopVariant], pools: Sequence[ShopPool]
) -> UndecodableBody | None:
    """Our tables hold a variant once and an item once, and each variant draws on an
    item of its product's."""
    items: set[ShopItemId] = set()
    for pool in pools:
        if pool.platform_item_id in items:
            return UndecodableBody(f"{pool.platform_item_id} twice")
        items.add(pool.platform_item_id)
    known: set[ShopVariantId] = set()
    for variant in variants:
        if variant.platform_variant_id in known:
            return UndecodableBody(f"{variant.platform_variant_id} twice")
        if variant.platform_item_id not in items:
            return UndecodableBody(f"no stock of {variant.platform_item_id}")
        known.add(variant.platform_variant_id)
    return None
