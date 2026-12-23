"""A fake provider is always a fake account, so the registries' kind check
keeps every fake out of prod."""

import asyncio
import random
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from postgresql_kit.connection import transaction

from mor.carriers.accounts import create_carrier_account
from mor.carriers.records import CarrierProvider, PriceExpiry
from mor.db.connect import connect
from mor.duties.lookups import create_vendor_account
from mor.duties.port import DutyProvider
from mor.ids import CarrierCode, DutyVendorName
from mor.provider_accounts import ProviderAccountKind


NOW = datetime(2026, 11, 20, 9, 30, tzinfo=UTC)


def test_a_fake_carrier_cannot_be_a_live_account(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn, transaction(conn):
            await create_carrier_account(
                conn,
                CarrierCode("carrier"),
                CarrierProvider.FAKE,
                ProviderAccountKind.LIVE,
                "http://mor/_fake/carrier/keyed/acct",
                timedelta(seconds=5),
                timedelta(hours=24),
                PriceExpiry.CARRIER_FIRST,
                NOW,
                rng,
            )

    with pytest.raises(psycopg.errors.CheckViolation):
        asyncio.run(body())


def test_a_fake_duty_vendor_cannot_be_a_sandbox_account(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        async with await connect(database_url) as conn, transaction(conn):
            await create_vendor_account(
                conn,
                DutyVendorName("acme"),
                DutyProvider.FAKE,
                ProviderAccountKind.SANDBOX,
                "http://mor/_fake/duty/acct",
                timedelta(seconds=5),
                NOW,
                rng,
            )

    with pytest.raises(psycopg.errors.CheckViolation):
        asyncio.run(body())
