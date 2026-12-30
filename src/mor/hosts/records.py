"""An address of a merchant's own (docs/design-in-shop.md §3)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from mor.ids import DnsLabel, HostName, MerchantHostId, MerchantId


class HostUse(StrEnum):
    """Matches the `host_use` enum type."""

    STOREFRONT = "storefront"
    CHECKOUT = "checkout"  # and the pages of its orders


class HostState(StrEnum):
    """Matches the `host_state` enum type."""

    ASKED = "asked"  # its record does not lead to us, not yet or not any more
    POINTING = "pointing"  # it does: we answer there, and it may have a certificate
    SERVING = "serving"  # it opened: buyers are sent there
    ENDED = "ended"  # its merchant took it away


class HostFinding(StrEnum):
    """Matches the `host_finding` enum type: what the last look saw."""

    ELSEWHERE = "elsewhere"  # another name, or none
    NOT_OPEN = "not_open"  # it leads to us, and does not open safely yet
    ANOTHERS = "anothers"  # we still serve it for another merchant
    OPEN = "open"


@dataclass(frozen=True, kw_only=True)
class MerchantHost:
    id: MerchantHostId
    merchant_id: MerchantId
    host: HostName
    used_for: HostUse
    state: HostState
    dns_label: DnsLabel
    look_number: int
    finding: HostFinding | None  # None: we have not looked yet
    found: str | None  # where its record leads, if to another name
    looked_at: datetime | None
    changed_at: datetime


@dataclass(frozen=True, kw_only=True)
class LockedHost(MerchantHost):
    """Read under its row lock (`mor.hosts.store.lock_host`)."""
