"""Whether a name leads to us, and opens there (docs/design-in-shop.md §3): one look at
its DNS record, then one at its page over https. Which way a worker looks is its entry
point's choice (`asks_the_network`): over the network on a server, and on a laptop a
stand-in that asks nobody."""

import asyncio
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx2

from mor.config import Environment, Settings
from mor.hosts.names import origin_at, record_target
from mor.ids import DnsLabel, HostName


# What we answer at each name we serve, for our own look and nobody else.
OPEN_PATH = "/.well-known/merchant-address"
OPEN_BODY = "This address is open."
DNS_TIMEOUT_SECONDS = 10
PAGE_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class Opens:
    """It leads to us, and a buyer's browser would open it."""


@dataclass(frozen=True)
class NotOpen:
    """It leads to us, and does not open yet: it has no certificate."""


@dataclass(frozen=True)
class LeadsElsewhere:
    found: str | None  # None: it has no record that names another


@dataclass(frozen=True)
class NoAnswer:
    """Says nothing of the name."""

    detail: str


type Look = Opens | NotOpen | LeadsElsewhere | NoAnswer
type LookAtHost = Callable[[httpx2.AsyncClient, HostName, DnsLabel], Awaitable[Look]]


@dataclass(frozen=True)
class NoSuchName:
    pass


type FinalName = Callable[[HostName], Awaitable[str | NoSuchName | NoAnswer]]


async def final_name(host: HostName) -> str | NoSuchName | NoAnswer:
    """The name at the end of its CNAME records, itself if it has none, as this
    machine's resolver finds it."""
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(DNS_TIMEOUT_SECONDS):
            found = await loop.getaddrinfo(
                host, 443, type=socket.SOCK_STREAM, flags=socket.AI_CANONNAME
            )
    except TimeoutError:
        return NoAnswer("the resolver gave no answer in time")
    except socket.gaierror as error:
        if error.errno in (socket.EAI_NONAME, socket.EAI_NODATA):
            return NoSuchName()
        return NoAnswer(f"the resolver failed: {error}")
    # The first entry alone carries the name.
    _, _, _, canonical, _ = found[0]
    return canonical.lower().removesuffix(".")


async def _opens(http: httpx2.AsyncClient, url: str) -> bool:
    """Its certificate is checked as a browser does, so a name that leads somewhere else
    by now opens nothing here."""
    try:
        async with asyncio.timeout(PAGE_TIMEOUT_SECONDS):
            answer = await http.get(url, follow_redirects=False)
    except httpx2.HTTPError, TimeoutError:
        return False
    return answer.status_code == 200 and answer.text == OPEN_BODY


def over_network(settings: Settings, name_of: FinalName = final_name) -> LookAtHost:
    async def look(
        http: httpx2.AsyncClient, host: HostName, dns_label: DnsLabel
    ) -> Look:
        found = await name_of(host)
        match found:
            case NoAnswer():
                return found
            case NoSuchName():
                return LeadsElsewhere(None)
            case str():
                pass
        if found != record_target(settings, dns_label):
            return LeadsElsewhere(None if found == host else found)
        url = f"{origin_at(settings, host)}{OPEN_PATH}"
        return Opens() if await _opens(http, url) else NotOpen()

    return look


def asks_the_network(settings: Settings) -> bool:
    """The sandbox is a server too: its names are https, and merchants' records lead to
    it."""
    match settings.environment:
        case Environment.PROD:
            return True
        case Environment.TEST:
            return settings.self_url.startswith("https://")
        case Environment.DEV:
            return False


async def on_this_machine(
    _http: httpx2.AsyncClient, host: HostName, _dns_label: DnsLabel
) -> Look:
    """On a laptop: a browser finds every name under `localhost` here, without a
    record, and no other."""
    return Opens() if host.endswith(".localhost") else LeadsElsewhere(None)
