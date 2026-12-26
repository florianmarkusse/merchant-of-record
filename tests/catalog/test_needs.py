"""What a variant still needs before it is sold (docs/design-storefront.md §4)."""

import random
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from mor.catalog.needs import (
    CustomsFacts,
    Need,
    SellerFacts,
    customs_facts,
    needs_of,
    shared_skus,
)
from mor.catalog.records import (
    CatalogDefaults,
    Product,
    ProductDetails,
    ProductState,
    ProductText,
    Variant,
    VariantDetails,
    main_text,
)
from mor.ids import (
    CountryCode,
    GoodsCategory,
    LanguageCode,
    MakerId,
    MerchantId,
    MerchantSku,
    ProductId,
    VariantId,
    new_uuid7,
)
from mor.merchants.records import KybState
from tests.catalog.support import LINEN_DRESS, dress_size


NOW = datetime(2026, 12, 26, 9, 30, tzinfo=UTC)
MAKER = MakerId(new_uuid7(NOW, random.Random(1)))
OTHER_MAKER = MakerId(new_uuid7(NOW, random.Random(2)))
SKU = MerchantSku("DRESS-S")
DEFAULTS = CatalogDefaults(origin_country=None, maker_id=MAKER, type_weights={})
SELLER = SellerFacts(
    kyb_state=KybState.APPROVED,
    has_ship_from=True,
    defaults=DEFAULTS,
    classified=frozenset({SKU}),
    shared=frozenset(),
)
SIZE_S = dress_size("S")


def test_a_variant_with_everything_needs_nothing() -> None:
    assert needs_of(SELLER, LINEN_DRESS, SIZE_S) == ()


@pytest.mark.parametrize(
    ("seller", "product", "variant", "need"),
    [
        (
            replace(SELLER, kyb_state=KybState.PENDING),
            LINEN_DRESS,
            SIZE_S,
            Need.MERCHANT_APPROVAL,
        ),
        (
            replace(SELLER, kyb_state=KybState.SUSPENDED),
            LINEN_DRESS,
            SIZE_S,
            Need.MERCHANT_APPROVAL,
        ),
        (replace(SELLER, has_ship_from=False), LINEN_DRESS, SIZE_S, Need.SHIP_FROM),
        (SELLER, replace(LINEN_DRESS, category=None), SIZE_S, Need.CATEGORY),
        (
            SELLER,
            replace(LINEN_DRESS, category=GoodsCategory("ceramics")),
            SIZE_S,
            Need.OFFERED_CATEGORY,
        ),
        (SELLER, replace(LINEN_DRESS, weight_g=None), SIZE_S, Need.WEIGHT),
        (SELLER, replace(LINEN_DRESS, origin_country=None), SIZE_S, Need.ORIGIN),
        (
            replace(SELLER, shared=frozenset({SKU})),
            LINEN_DRESS,
            SIZE_S,
            Need.UNIQUE_SKU,
        ),
        (
            replace(SELLER, classified=frozenset[MerchantSku]()),
            LINEN_DRESS,
            SIZE_S,
            Need.CLASSIFICATION,
        ),
        (
            replace(SELLER, defaults=replace(DEFAULTS, maker_id=None)),
            LINEN_DRESS,
            SIZE_S,
            Need.MAKER,
        ),
        (
            SELLER,
            replace(LINEN_DRESS, state=ProductState.INACTIVE),
            SIZE_S,
            Need.ACTIVE,
        ),
        (SELLER, LINEN_DRESS, replace(SIZE_S, stock=0), Need.STOCK),
        (SELLER, LINEN_DRESS, replace(SIZE_S, stock=-1), Need.STOCK),
    ],
)
def test_each_thing_missing_is_the_one_need(
    seller: SellerFacts, product: ProductDetails, variant: VariantDetails, need: Need
) -> None:
    assert needs_of(seller, product, variant) == (need,)


def test_without_a_sku_there_is_no_code_either() -> None:
    variant = replace(SIZE_S, merchant_sku=None)
    assert needs_of(SELLER, LINEN_DRESS, variant) == (Need.SKU, Need.CLASSIFICATION)


def test_a_variants_own_value_goes_before_its_products_and_that_before_the_shops() -> (
    None
):
    shop = CatalogDefaults(
        origin_country=CountryCode("CN"),
        maker_id=MAKER,
        type_weights={"Dresses": 400, "Shoes": 900},
    )
    bare = replace(LINEN_DRESS, origin_country=None, weight_g=None)
    own = replace(LINEN_DRESS, maker_id=OTHER_MAKER)
    variant = replace(SIZE_S, weight_g=300, origin_country=CountryCode("TH"))
    assert customs_facts(shop, bare, SIZE_S) == CustomsFacts(
        400, CountryCode("CN"), MAKER
    )
    assert customs_facts(shop, own, SIZE_S) == CustomsFacts(
        350, CountryCode("VN"), OTHER_MAKER
    )
    assert customs_facts(shop, own, variant) == CustomsFacts(
        300, CountryCode("TH"), OTHER_MAKER
    )


def _product(rng: random.Random, *variants: VariantDetails) -> Product:
    stored: list[Variant] = []
    for variant in variants:
        stored.append(Variant(VariantId(new_uuid7(NOW, rng)), variant))
    return Product(
        id=ProductId(new_uuid7(NOW, rng)),
        merchant_id=MerchantId(new_uuid7(NOW, rng)),
        details=LINEN_DRESS,
        variants=tuple(stored),
    )


def test_a_sku_is_shared_within_a_product_and_between_two(rng: random.Random) -> None:
    no_sku = replace(SIZE_S, merchant_sku=None)
    small, medium, large = SIZE_S, dress_size("M"), dress_size("L")
    products = [
        _product(rng, small, small, medium, no_sku, no_sku),
        _product(rng, medium, large),
    ]
    assert shared_skus(products) == {"DRESS-S", "DRESS-M"}


def test_the_title_is_the_english_one_else_the_first_language() -> None:
    thai = ProductText(LanguageCode("th"), "Thai title", "")
    vietnamese = ProductText(LanguageCode("vi"), "Vietnamese title", "")
    english = LINEN_DRESS.texts[0]
    assert main_text(replace(LINEN_DRESS, texts=(vietnamese, english))) == english
    assert main_text(replace(LINEN_DRESS, texts=(vietnamese, thai))) == thai


def test_a_product_has_a_text_and_only_https_images() -> None:
    with pytest.raises(ValueError, match="title"):
        replace(LINEN_DRESS, texts=())
    with pytest.raises(ValueError, match="https"):
        replace(LINEN_DRESS, image_urls=("javascript:alert(1)",))
