"""Where a storefront is found (docs/design-storefront.md §6): each has a host of its
own, made from its slug by the pattern in our settings. Pure."""

from urllib.parse import urlsplit

from mor.config import SLUG_PLACE, Settings
from mor.ids import StorefrontSlug


def storefront_origin(settings: Settings, slug: StorefrontSlug) -> str:
    return settings.storefront_origin.replace(SLUG_PLACE, slug)


def slug_at(settings: Settings, host: str) -> StorefrontSlug | None:
    """The slug in a request's `Host`; None where that is no storefront's address. A
    slug nobody has is one too, so that no page of ours is ever shown there."""
    before, _, after = urlsplit(settings.storefront_origin).netloc.partition(SLUG_PLACE)
    name = host.lower()
    if not name.startswith(before) or not name.endswith(after):
        return None
    slug = name[len(before) : len(name) - len(after)]
    return StorefrontSlug(slug) if slug and "." not in slug else None
