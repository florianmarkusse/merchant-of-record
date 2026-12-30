"""Which names may be a merchant's own address, and where its record has to lead
(docs/design-in-shop.md §3). Pure."""

import random
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from mor.config import SLUG_PLACE, Settings
from mor.ids import DnsLabel, HostName


LONGEST_NAME = 253
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_BASE32 = "abcdefghijklmnopqrstuvwxyz234567"
_LABEL_LETTERS = 26  # 130 bits: nobody guesses one


@dataclass(frozen=True)
class NameNotTaken:
    """It cannot be an address of a merchant's own."""

    reason: Literal["not_a_name", "bare_domain", "ours"]


def new_dns_label(rng: random.Random) -> DnsLabel:
    letters: list[str] = []
    for _ in range(_LABEL_LETTERS):
        letters.append(rng.choice(_BASE32))
    return DnsLabel(f"to-{''.join(letters)}")


def without_port(netloc: str) -> str:
    return netloc.lower().rpartition(":")[0] if ":" in netloc else netloc.lower()


def _our_domain(settings: Settings) -> str:
    """What every storefront's address ends in."""
    pattern = without_port(urlsplit(settings.storefront_origin).netloc)
    return pattern.removeprefix(f"{SLUG_PLACE}.")


def record_target(settings: Settings, dns_label: DnsLabel) -> str:
    """The name the merchant's record has to give. It is below our storefronts' domain,
    whose names all lead to us already."""
    return f"{dns_label}.{_our_domain(settings)}"


def origin_at(settings: Settings, host: HostName) -> str:
    """As our storefronts' addresses are: https, but on a laptop."""
    parts = urlsplit(settings.storefront_origin)
    _, colon, port = parts.netloc.partition(":")
    return f"{parts.scheme}://{host}{colon}{port}"


def _is_ours(settings: Settings, name: str) -> bool:
    self_name = without_port(urlsplit(settings.self_url).netloc)
    if name == self_name or name.endswith(f".{self_name}"):
        return True
    domain = _our_domain(settings)
    if domain == "localhost":  # of a laptop's names only one label is a storefront's
        return False
    return name == domain or name.endswith(f".{domain}")


def parse_host(settings: Settings, text: str) -> HostName | NameNotTaken:
    """What a person typed or pasted."""
    name = text.strip().lower().removeprefix("https://").removeprefix("http://")
    name = name.removesuffix("/").removesuffix(".")
    labels = name.split(".")
    if len(name) > LONGEST_NAME or len(labels) < 2:
        return NameNotTaken("not_a_name")
    for each in labels:
        if _LABEL.fullmatch(each) is None:
            return NameNotTaken("not_a_name")
    if not any(letter.isalpha() for letter in labels[-1]):
        return NameNotTaken("not_a_name")  # an IP address
    if _is_ours(settings, name):
        return NameNotTaken("ours")
    # A bare domain takes no such record. That of a country's second level
    # (`merchant.com.vn`) is not told apart here: its merchant cannot add the record.
    return NameNotTaken("bare_domain") if len(labels) == 2 else HostName(name)
