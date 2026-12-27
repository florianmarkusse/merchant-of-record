"""The Sandbox Shop's storefront, live: what its merchant does in our app, for the smoke
suite until that page is there (docs/plan-storefront.md, 6c).

    uv run python -m tests_browser.go_live
"""

import asyncio
import os
import random
from datetime import UTC, datetime

from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.catalog.entering import lock_entry_by_hand
from mor.config import load_settings
from mor.db.connect import connect
from mor.ids import ActorId
from mor.merchants.store import merchants
from mor.seed import SANDBOX_MERCHANT, SANDBOX_SHOP
from mor.storefront.settings import Moved, go_live
from mor.storefront.store import shop_came


MERCHANT = Actor(ActorKind.SYSTEM, ActorId("smoke"))


async def _main() -> None:
    settings = load_settings(os.environ)
    now = datetime.now(UTC)
    rng = random.SystemRandom()
    async with await connect(settings.database_url) as conn, transaction(conn):
        for seller in await merchants(conn):
            if seller.legal_name == SANDBOX_MERCHANT[0]:
                await shop_came(conn, seller.id, SANDBOX_SHOP, MERCHANT, now, rng)
                entry = await lock_entry_by_hand(conn, seller.id)
                moved = await go_live(conn, entry, settings.environment, MERCHANT, now)
                assert moved == Moved(), moved


if __name__ == "__main__":
    asyncio.run(_main())
