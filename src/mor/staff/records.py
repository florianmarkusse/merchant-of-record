"""Staff who sign in to `/staff/` and `/_fake/` (docs/design-sign-in.md §6)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from email_kit.address import EmailAddress

from mor.ids import PersonId


class StaffAccessState(StrEnum):
    """Matches the `staff_access_state` enum type."""

    GIVEN = "given"
    ENDED = "ended"


@dataclass(frozen=True, kw_only=True)
class StaffMember:
    """An active staff person."""

    id: PersonId
    email: EmailAddress
    since: datetime
    totp_enrolled_at: datetime | None
