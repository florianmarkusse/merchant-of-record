"""A storefront's name in its address (docs/design-storefront.md §6)."""

import re

import pytest
from hypothesis import given, strategies

from mor.ids import ShopDomain, StorefrontSlug
from mor.storefront.slugs import RESERVED, numbered, parse_slug, slug_from


SHOP = ShopDomain("lua-ha-dong.myshop.example")
# As the table's CHECK has it.
LABEL = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


@pytest.mark.parametrize(
    ("name", StorefrontSlug("slug")),
    [
        ("Linen House", StorefrontSlug("linen-house")),
        ("Linen & Co.", StorefrontSlug("linen-co")),
        ("Lụa Hà Đông", StorefrontSlug("lua-ha-dong")),
        ("Đẹp", StorefrontSlug("dep")),
        ("ร้านผ้าไหม", StorefrontSlug("lua-ha-dong")),
        ("2026", StorefrontSlug("lua-ha-dong")),
        ("Checkout", StorefrontSlug("checkout-store")),
        ("", StorefrontSlug("lua-ha-dong")),
    ],
)
def test_a_slug_is_the_name_in_latin_letters_or_the_shops_address(
    name: str, slug: StorefrontSlug
) -> None:
    assert slug_from(name, SHOP) == slug


@given(
    name=strategies.text(max_size=80),
    domain=strategies.text(max_size=80),
    number=strategies.integers(1, 10**6),
)
def test_every_name_gives_one_label_of_a_host_that_is_not_ours(
    name: str, domain: str, number: int
) -> None:
    slug = numbered(slug_from(name, ShopDomain(domain)), number)
    assert LABEL.fullmatch(slug), slug
    assert len(slug) <= 63
    assert slug not in RESERVED


@pytest.mark.parametrize(
    ("typed", "slug"),
    [
        ("linen-house", StorefrontSlug("linen-house")),
        (" Linen2 ", StorefrontSlug("linen2")),
        ("checkout", None),
        ("Checkout", None),
        ("fake-psp", None),
        ("linen house", None),
        ("linen--house", None),
        ("-linen", None),
        ("linen.house", None),
        ("lụa", None),
        ("a" * 41, None),
        ("", None),
    ],
)
def test_an_address_a_person_types_is_a_free_label_of_a_host_or_refused(
    typed: str, slug: StorefrontSlug | None
) -> None:
    assert parse_slug(typed) == slug
