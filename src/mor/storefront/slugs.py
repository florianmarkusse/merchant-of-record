"""The name a storefront has in its address (docs/design-storefront.md §6). Pure."""

import re
import unicodedata

from mor.ids import ShopDomain, StorefrontSlug


# Hosts of ours, now or likely later, that no storefront may stand at.
RESERVED = frozenset(
    {
        "admin",
        "api",
        "app",
        "checkout",
        "example",
        "fake-psp",  # the fake PSP's, in the test setup
        "help",
        "mail",
        "marketplace",
        "pay",
        "shop",
        "staff",
        "static",
        "status",
        "support",
        "www",
    }
)
MOST_LETTERS = 40  # so that a number still fits a host name's 63
_A_LABEL = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_NOT_IN_A_HOST = re.compile(r"[^a-z0-9]+")


def _plain(text: str) -> str:
    """Latin letters without their marks, and digits, with a hyphen between words."""
    # Unicode takes đ for a letter of its own, not for a marked d.
    lowered = text.lower().replace("đ", "d")
    letters = unicodedata.normalize("NFKD", lowered)
    unmarked = "".join(each for each in letters if not unicodedata.combining(each))
    return _NOT_IN_A_HOST.sub("-", unmarked).strip("-")[:MOST_LETTERS].strip("-")


def slug_from(name: str, shop_domain: ShopDomain) -> StorefrontSlug:
    """Of the merchant's name, or of its shop's address where that leaves no letter."""
    plain = _plain(name)
    if not any(each.isalpha() for each in plain):
        plain = _plain(shop_domain.partition(".")[0])
    if plain == "" or plain in RESERVED:
        plain = f"{plain}-store".strip("-")
    return StorefrontSlug(plain)


def parse_slug(text: str) -> StorefrontSlug | None:
    """One a person chose; None where it is no name of a host, or one kept for ours."""
    slug = text.strip().lower()
    if slug in RESERVED or len(slug) > MOST_LETTERS or not _A_LABEL.fullmatch(slug):
        return None
    return StorefrontSlug(slug)


def numbered(slug: StorefrontSlug, number: int) -> StorefrontSlug:
    """The one to try where the ones before are taken."""
    return slug if number == 1 else StorefrontSlug(f"{slug}-{number}")
