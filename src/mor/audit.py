from dataclasses import dataclass
from enum import StrEnum

from mor.ids import ActorId


class ActorKind(StrEnum):
    """Who or what made a change; matches the `actor_kind` enum type."""

    SYSTEM = "system"
    STAFF = "staff"
    MERCHANT_API_KEY = "merchant_api_key"
    MERCHANT_SHOP = "merchant_shop"  # who opened our app in a shop's admin
    PERSON = "person"  # who signed in to us as a merchant (docs/design-sign-in.md)
    BUYER = "buyer"  # who holds the order page's link


@dataclass(frozen=True)
class Actor:
    """Passed into every write, so each change records who made it."""

    kind: ActorKind
    id: ActorId
