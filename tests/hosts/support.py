"""Merchants' own addresses against a made-up DNS, and a made-up authority that gives a
certificate to each name our app allows (docs/design-in-shop.md §3)."""

import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx2
from messaging_kit.outcome import Failed
from postgresql_kit.connection import transaction
from postgresql_kit.rows import all_values

from mor.audit import Actor, ActorKind
from mor.catalog.entering import LockedEntry, lock_entry_by_hand
from mor.db.connect import Connection, connect
from mor.hosts.flow import ask_for_host
from mor.hosts.looking import Look, LookAtHost, NoAnswer, NoSuchName, over_network
from mor.hosts.names import record_target
from mor.hosts.records import HostState, HostUse, MerchantHost
from mor.hosts.store import answered_names, hosts_of
from mor.ids import ActorId, DnsLabel, HostName, MerchantId
from mor.messaging.worker import drain_once
from tests.helpers import ENV, KEYS, Wired, settings_at


OWNER = Actor(ActorKind.PERSON, ActorId("owner"))
ABROAD = HostName("abroad.fruit.example")
PAY = HostName("checkout.fruit.example")


@dataclass(kw_only=True)
class Names:
    """The world's DNS and certificates, which a test changes."""

    records: dict[HostName, str] = field(default_factory=dict[HostName, str])
    resolver_is_down: bool = False
    gives_certificates: bool = True

    async def final_name(self, host: HostName) -> str | NoSuchName | NoAnswer:
        if self.resolver_is_down:
            return NoAnswer("the resolver is down")
        return self.records.get(host, NoSuchName())


class _Authority(httpx2.AsyncBaseTransport):
    """A name opens once whoever fetches our certificates may have one for it. Inherits
    because httpx2 transports must."""

    def __init__(self, url: str, names: Names, wired: Wired) -> None:
        self.url = url
        self.names = names
        self.wired = wired

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        async with await connect(self.url) as conn:
            may = request.url.host in await answered_names(conn)
        if not may or not self.names.gives_certificates:
            raise httpx2.ConnectError("no certificate", request=request)
        return await httpx2.ASGITransport(app=self.wired.app).handle_async_request(
            request
        )


def looking_at(url: str, names: Names, wired: Wired) -> LookAtHost:
    look = over_network(settings_at(url), names.final_name)
    browser = httpx2.AsyncClient(transport=_Authority(url, names, wired))

    async def through_the_authority(
        _http: httpx2.AsyncClient, host: HostName, dns_label: DnsLabel
    ) -> Look:
        return await look(browser, host, dns_label)

    return through_the_authority


async def entering[R](
    conn: Connection,
    merchant_id: MerchantId,
    step: Callable[[LockedEntry], Awaitable[R]],
) -> R:
    async with transaction(conn):
        return await step(await lock_entry_by_hand(conn, merchant_id))


async def ask(
    conn: Connection,
    merchant_id: MerchantId,
    host: HostName,
    used_for: HostUse,
    now: datetime,
    rng: random.Random,
) -> MerchantHost:
    await entering(
        conn,
        merchant_id,
        lambda entry: ask_for_host(conn, entry, host, used_for, OWNER, now, rng),
    )
    return await its(conn, merchant_id, used_for)


async def its(
    conn: Connection, merchant_id: MerchantId, used_for: HostUse
) -> MerchantHost:
    for host in await hosts_of(conn, merchant_id):
        if host.used_for == used_for:
            return host
    raise AssertionError(f"{merchant_id} has no address as its {used_for}")


def target_of(url: str, host: MerchantHost) -> str:
    return record_target(settings_at(url), host.dns_label)


async def look_until_quiet(
    url: str, wired: Wired, look: LookAtHost, now: datetime, rng: random.Random
) -> None:
    """The worker does all that is due now."""
    async with await connect(url) as worker:
        for _ in range(100):
            results = await drain_once(
                worker, wired.http, ENV, KEYS, now, rng, look_at_host=look
            )
            for result in results:
                assert not isinstance(result, Failed), result
            if not results:
                return
    raise AssertionError("the worker never caught up")


async def states_of(conn: Connection, host: MerchantHost) -> list[HostState]:
    """Each it was in, in order."""
    return await all_values(
        conn,
        "SELECT state FROM merchant_host_change WHERE merchant_host_id = %(id)s"
        " ORDER BY number",
        {"id": host.id},
        HostState,
    )


async def serve(
    url: str,
    wired: Wired,
    names: Names,
    merchant_id: MerchantId,
    host: HostName,
    used_for: HostUse,
    clock: list[datetime],
    rng: random.Random,
) -> MerchantHost:
    """Asked for, its record set, and in use."""
    async with await connect(url) as conn:
        asked = await ask(conn, merchant_id, host, used_for, clock[0], rng)
        names.records[host] = target_of(url, asked)
        look = looking_at(url, names, wired)
        await look_until_quiet(url, wired, look, clock[0], rng)
        clock[0] += timedelta(minutes=1)
        await look_until_quiet(url, wired, look, clock[0], rng)
        served = await its(conn, merchant_id, used_for)
    assert served.state == HostState.SERVING, served
    return served
