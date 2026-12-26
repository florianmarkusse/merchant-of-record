"""The shop port: whose session opened our app, a shop's tokens, what the shop is
called, and what its webhooks say (docs/design-storefront.md §2, §9). Our records and
result unions, no platform's words.

A token call moves nothing and may always be sent again: a platform either gives a new
token, or refuses. So it has no duplicate guard, and a lost answer is only asked
again."""

import re
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum

from mor.ids import CountryCode, ShopDomain
from mor.vendor_failures import CallFailure


_SHOP_DOMAIN = re.compile(r"[a-z0-9][a-z0-9.-]*")


def parse_shop_domain(text: str) -> ShopDomain | None:
    """A shop's permanent address there, as the tables' CHECK takes it."""
    if _SHOP_DOMAIN.fullmatch(text) is None:
        return None
    return ShopDomain(text)


@dataclass(frozen=True)
class SessionRefused:
    """Not a session the platform signed for our app, or one that has ended."""

    detail: str


@dataclass(frozen=True, kw_only=True)
class AccessGranted:
    token: str = field(repr=False)
    lasts: timedelta
    refresh_token: str | None = field(repr=False)


@dataclass(frozen=True)
class AccessRefused:
    """The shop does not have our app, or what we hold is no longer good. The
    platforms do not say which."""

    detail: str


type AccessResult = AccessGranted | AccessRefused | CallFailure


@dataclass(frozen=True)
class SignedRequest:
    """A request for a token, signed with our own key, good for one try."""

    assertion: str = field(repr=False)


@dataclass(frozen=True)
class RefreshRequest:
    refresh_token: str = field(repr=False)


@dataclass(frozen=True)
class SessionRequest:
    session_token: str = field(repr=False)


# How a token is asked for: the first of a shop, or the next one.
type AccessRequest = SignedRequest | RefreshRequest | SessionRequest


@dataclass(frozen=True)
class ShopProfile:
    name: str
    country: CountryCode


type ProfileResult = ShopProfile | AccessRefused | CallFailure


class NoticeKind(StrEnum):
    """What a webhook tells us. Never stored: the topic is."""

    UNINSTALLED = "uninstalled"
    OTHER = "other"


@dataclass(frozen=True, kw_only=True)
class WebhookHeaders:
    """The names of the headers a platform sends beside the body. `delivery_header` is
    None where it documents no id."""

    signature_header: str
    shop_header: str
    topic_header: str
    delivery_header: str | None
