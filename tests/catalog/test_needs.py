"""What a variant still needs before it is sold (docs/design-storefront.md §4)."""

import random
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from fractions import Fraction

import pytest

from mor.catalog.needs import (
    CustomsFacts,
    Need,
    SellerFacts,
    category_of_code,
    customs_facts,
    needs_of,
    skus_given_twice,
    skus_without_one_code,
    variants_alike,
)
from mor.catalog.quantities import Supply
from mor.catalog.records import (
    CatalogDefaults,
    Product,
    ProductDetails,
    ProductState,
    ProductText,
    StockPool,
    Variant,
    VariantDetails,
    main_text,
)
from mor.catalog.shop_prices import AsListed, ShopPrices, TaxAnswer, TaxTakenOut
from mor.ids import (
    CountryCode,
    GoodsCategory,
    HsCode,
    LanguageCode,
    MakerId,
    MerchantId,
    MerchantSku,
    ProductId,
    ShopConnectionId,
    StockPoolId,
    VariantId,
    new_uuid7,
)
from mor.markets.records import Category
from mor.merchants.records import KybState
from tests.catalog.support import LINEN_DRESS, MAILER, dress_size


NOW = datetime(2026, 12, 26, 9, 30, tzinfo=UTC)
MAKER = MakerId(uuid.UUID(int=1))
OTHER_MAKER = MakerId(uuid.UUID(int=2))
SHOP = ShopConnectionId(uuid.UUID(int=5))
SKU = MerchantSku("DRESS-S")
APPAREL = GoodsCategory("apparel")
CERAMICS = GoodsCategory("ceramics")
DEFAULTS = CatalogDefaults(origin_country=None, maker_id=MAKER, type_weights={})
SELLER = SellerFacts(
    kyb_state=KybState.APPROVED,
    ship_from=CountryCode("VN"),
    boxes=(MAILER,),
    defaults=DEFAULTS,
    codes={SKU: HsCode("620449")},
    categories=(
        Category(APPAREL, "Apparel", (HsCode("61"), HsCode("62"))),
        Category(CERAMICS, "Ceramics", (HsCode("6911"),)),
        Category(GoodsCategory("boxes"), "Boxes", (HsCode("6210"),)),
    ),
    shops={},
    left=frozenset(),
    supplies={},
    shared=frozenset(),
    alike=frozenset(),
)
SIZE_S = dress_size("S")


def _of(
    details: ProductDetails, rng: random.Random, shop: ShopConnectionId | None = None
) -> Product:
    return Product(
        id=ProductId(new_uuid7(NOW, rng)),
        merchant_id=MerchantId(new_uuid7(NOW, rng)),
        connection_id=shop,
        pools=(),
        details=details,
        variants=(),
    )


def _needs(
    seller: SellerFacts,
    product: Product,
    details: VariantDetails,
    chosen: GoodsCategory | None,
    rng: random.Random,
    stock: int | None = 3,
) -> tuple[Need, ...]:
    """With as many for our buyers as the shop has."""
    pool_id = StockPoolId(new_uuid7(NOW, rng))
    variant = Variant(VariantId(new_uuid7(NOW, rng)), pool_id, details)
    supply = Supply(
        variant_id=variant.id,
        stock_pool_id=pool_id,
        quantity_id=None,
        is_own=False,
        there_are=stock,
        taken=0,
        being_paid=0,
        held_back=False,
        installed=True,
    )
    known = replace(seller, supplies={variant.id: supply})
    return needs_of(known, product, variant, chosen)


def test_a_variant_with_everything_needs_nothing(rng: random.Random) -> None:
    assert _needs(SELLER, _of(LINEN_DRESS, rng), SIZE_S, None, rng) == ()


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
        (replace(SELLER, ship_from=None), LINEN_DRESS, SIZE_S, Need.SHIP_FROM),
        (
            replace(SELLER, codes={SKU: HsCode("847330")}),
            LINEN_DRESS,
            SIZE_S,
            Need.CATEGORY,
        ),
        (
            replace(SELLER, codes={SKU: HsCode("691110")}),
            LINEN_DRESS,
            SIZE_S,
            Need.OFFERED_CATEGORY,
        ),
        (SELLER, replace(LINEN_DRESS, weight_g=None), SIZE_S, Need.WEIGHT),
        (replace(SELLER, boxes=()), LINEN_DRESS, SIZE_S, Need.BOX),
        # Heavier than the mailer takes.
        (SELLER, replace(LINEN_DRESS, weight_g=2_001), SIZE_S, Need.BOX),
        (SELLER, replace(LINEN_DRESS, origin_country=None), SIZE_S, Need.ORIGIN),
        (
            replace(SELLER, shared=frozenset({SKU})),
            LINEN_DRESS,
            SIZE_S,
            Need.UNIQUE_SKU,
        ),
        (
            replace(SELLER, codes={}),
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
    ],
)
def test_each_thing_missing_is_the_one_need(
    seller: SellerFacts,
    product: ProductDetails,
    variant: VariantDetails,
    need: Need,
    rng: random.Random,
) -> None:
    assert _needs(seller, _of(product, rng), variant, None, rng) == (need,)


@pytest.mark.parametrize(
    ("include_tax", "answer", "needs"),
    [
        (None, None, (Need.PRICE_READING,)),
        (False, None, ()),
        (True, None, (Need.PRICE_READING,)),
        (True, AsListed(), ()),
        (True, TaxTakenOut(Fraction(1, 10)), ()),
    ],
)
def test_a_price_that_may_include_tax_needs_the_merchants_answer(
    include_tax: bool | None,
    answer: TaxAnswer | None,
    needs: tuple[Need, ...],
    rng: random.Random,
) -> None:
    prices = ShopPrices(include_tax=include_tax, setting_number=1, answer=answer)
    seller = replace(SELLER, shops={SHOP: prices})
    assert _needs(seller, _of(LINEN_DRESS, rng, SHOP), SIZE_S, None, rng) == needs


def test_stock_the_shop_does_not_count_is_in_stock(rng: random.Random) -> None:
    assert _needs(SELLER, _of(LINEN_DRESS, rng), SIZE_S, None, rng, stock=None) == ()
    for none_left in (0, -1):
        needs = _needs(
            SELLER, _of(LINEN_DRESS, rng), SIZE_S, None, rng, stock=none_left
        )
        assert needs == (Need.STOCK,)


def test_without_a_sku_there_is_no_code_either(rng: random.Random) -> None:
    variant = replace(SIZE_S, merchant_sku=None)
    assert _needs(SELLER, _of(LINEN_DRESS, rng), variant, None, rng) == (
        Need.SKU,
        Need.CLASSIFICATION,
    )


def test_a_chosen_category_goes_before_the_codes(rng: random.Random) -> None:
    unknown = replace(SELLER, codes={SKU: HsCode("847330")})
    assert _needs(unknown, _of(LINEN_DRESS, rng), SIZE_S, APPAREL, rng) == ()
    assert _needs(SELLER, _of(LINEN_DRESS, rng), SIZE_S, CERAMICS, rng) == (
        Need.OFFERED_CATEGORY,
    )


def test_the_longest_prefix_of_a_code_gives_its_category() -> None:
    assert category_of_code(SELLER.categories, HsCode("620449")) == APPAREL
    assert category_of_code(SELLER.categories, HsCode("621010")) == "boxes"
    assert category_of_code(SELLER.categories, HsCode("630110")) is None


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
    pools: list[StockPool] = []
    for variant in variants:
        pool = StockPool(StockPoolId(new_uuid7(NOW, rng)), 3)
        pools.append(pool)
        stored.append(Variant(VariantId(new_uuid7(NOW, rng)), pool.id, variant))
    return Product(
        id=ProductId(new_uuid7(NOW, rng)),
        merchant_id=MerchantId(new_uuid7(NOW, rng)),
        connection_id=None,
        pools=tuple(pools),
        details=LINEN_DRESS,
        variants=tuple(stored),
    )


def test_a_sku_is_given_twice_where_two_products_carry_it_and_not_within_one(
    rng: random.Random,
) -> None:
    no_sku = replace(SIZE_S, merchant_sku=None)
    small, medium, large = SIZE_S, dress_size("M"), dress_size("L")
    products = [
        _product(rng, small, small, medium, no_sku, no_sku),
        _product(rng, medium, large),
    ]
    twice = skus_given_twice(products)
    assert list(twice) == ["DRESS-M"]
    first, second = products
    assert [carrier.product for carrier in twice[MerchantSku("DRESS-M")]] == [
        first,
        second,
    ]


def test_one_good_in_two_products_is_not_given_twice_and_needs_one_code(
    rng: random.Random,
) -> None:
    alone, in_a_set = _product(rng, SIZE_S), _product(rng, SIZE_S, dress_size("M"))
    listed = replace(in_a_set.variants[0], stock_pool_id=alone.pools[0].id)
    in_a_set = replace(in_a_set, variants=(listed, in_a_set.variants[1]))
    products = [alone, in_a_set]
    assert skus_given_twice(products) == {}
    one, other = HsCode("620449"), HsCode("610910")
    for codes, waits in (
        ({}, False),
        ({alone.id: one}, True),
        ({alone.id: one, in_a_set.id: other}, True),
        ({alone.id: one, in_a_set.id: one}, False),
    ):
        assert (SKU in skus_without_one_code(products, codes)) == waits
    # A third that its shop counts apart: which goods the SKU names is not known.
    products.append(_product(rng, SIZE_S))
    assert list(skus_given_twice(products)) == [SKU]
    assert skus_without_one_code(products, {alone.id: one}) == {}


def test_two_variants_of_a_product_with_the_same_options_are_alike(
    rng: random.Random,
) -> None:
    small, medium = SIZE_S, dress_size("M")
    dearer = replace(small, merchant_sku=None, price=medium.price)
    products = [_product(rng, small, medium, dearer), _product(rng, small)]
    first, _, last = products[0].variants
    alike = variants_alike(products)
    assert alike == {first.id, last.id}
    seller = replace(SELLER, alike=alike)
    for variant in products[0].variants:
        needs = needs_of(seller, products[0], variant, None)
        assert (Need.UNIQUE_CHOICE in needs) == (variant.id in alike)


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
