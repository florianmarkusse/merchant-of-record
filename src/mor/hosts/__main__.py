"""The merchants' own addresses that may have a certificate, one on a line, for the
server's job that gets them (`deploy/merchant_certs.py`, docs/design-in-shop.md §3).

    uv run python -m mor.hosts
"""

import asyncio
import os
import sys

from mor.config import load_settings
from mor.db.connect import connect
from mor.hosts.store import answered_names


async def _main() -> int:
    settings = load_settings(os.environ)
    async with await connect(settings.database_url) as conn:
        for name in await answered_names(conn):
            print(name)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
