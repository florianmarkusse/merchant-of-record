"""A made-up product, for the tests of the catalog and its pages."""

import re

from mor.catalog.boxes import Box
from mor.catalog.records import (
    ENGLISH,
    HandmadeVariant,
    ProductDetails,
    ProductState,
    ProductText,
    VariantDetails,
)
from mor.ids import CountryCode, HsCode, MerchantSku
from mor.money.amount import Money
from mor.money.currency import Currency


MAILER = Box(
    name="Mailer",
    length_mm=200,
    width_mm=150,
    height_mm=100,
    weight_g=50,
    max_goods_g=2_000,
)
LINEN_DRESS = ProductDetails(
    state=ProductState.ACTIVE,
    texts=(ProductText(ENGLISH, "Linen dress", "Woven, sleeveless."),),
    product_type="Dresses",
    material="100% linen",
    origin_country=CountryCode("VN"),
    weight_g=350,
    maker_id=None,
    option_names=("Size",),
    image_urls=(),
)


def dress_size(size: str) -> VariantDetails:
    return VariantDetails(
        option_values=(size,),
        merchant_sku=MerchantSku(f"DRESS-{size}"),
        price=Money(890_000, Currency.VND),
        weight_g=None,
        origin_country=None,
        merchant_hs_code=HsCode("620449"),
    )


def handmade(*variants: VariantDetails) -> tuple[HandmadeVariant, ...]:
    """Three of each."""
    return tuple(HandmadeVariant(each, stock=3) for each in variants)


def shown_on(page: str) -> str:
    """What the product page's form brings back beside the code."""
    found = re.search(r'name="shown" value="([0-9a-f]{64})"', page)
    assert found is not None, page
    return found[1]
