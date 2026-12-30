"""People who sign in to us, and which merchants' pages each has
(docs/design-sign-in.md §1)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from email_kit.address import EmailAddress

from mor.ids import PersonId


class MerchantAccessState(StrEnum):
    """Matches the `merchant_access_state` enum type."""

    GIVEN = "given"
    ENDED = "ended"


@dataclass(frozen=True)
class Person:
    id: PersonId
    email: EmailAddress


@dataclass(frozen=True)
class PersonWithAccess:
    """One of a merchant's people."""

    id: PersonId
    email: EmailAddress
    since: datetime
