"""Serve the web app (docs/design-test-setup.md §2).

    ENVIRONMENT=test DATABASE_URL=postgresql:///mor_sandbox \\
        uv run --env-file .env.sandbox python -m mor.web.serve

Listens on SELF_URL's host and port. Outside prod the fakes are part of
the app, and their webhooks come back to SELF_URL over real HTTP, as a
vendor's would. Outside prod uvicorn reloads it when a file under src/
changes (`--reload`, which needs the app as a factory it imports by name);
a reload does not migrate, load markets or seed.
"""

import asyncio
import os
import random
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import conventions_core.tasks
import httpx2
import postgresql_kit.connection
import uvicorn
from starlette.applications import Starlette
from starlette.types import ASGIApp

import mor.dev_vendors.app
import mor.dev_vendors.connection
from mor.config import Environment, load_settings
from mor.dev_vendors.hang import hang_a_minute
from mor.emails import PREVIEW_FILE, into_mailbox, over_smtp
from mor.web.live import Live
from mor.web.main import Fakes, make_app


# Longer than any handler of ours takes; a fake's webhook that gets no
# answer in time counts as failed and is redelivered.
WEBHOOK_TIMEOUT_SECONDS = 10
SOURCE = Path(__file__).resolve().parent.parent.parent  # src/


def _now() -> datetime:
    return datetime.now(UTC)


def _rng() -> random.Random:
    return random.SystemRandom()


async def _hang() -> None:
    await hang_a_minute(asyncio.sleep)


def create_app() -> ASGIApp:
    """uvicorn's app factory: settings from the environment, and the
    clients closed when the app shuts down."""
    settings = load_settings(os.environ)
    outgoing = httpx2.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS)
    vendors = httpx2.AsyncClient()
    fakes = None
    if settings.environment != Environment.PROD:
        fakes = Fakes(
            mor.dev_vendors.app.make_app(
                settings.database_url,
                mor.dev_vendors.connection.connect,
                outgoing,
                _now,
                _hang,
            ),
            outgoing,
        )

    if settings.smtp is None:
        PREVIEW_FILE.parent.mkdir(exist_ok=True)
        send_email = into_mailbox([], PREVIEW_FILE)
    else:
        send_email = over_smtp(settings.smtp)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None]:
        yield
        await outgoing.aclose()
        await vendors.aclose()

    runtime = Live(
        clock=_now, sleep=asyncio.sleep, tasks=conventions_core.tasks.plain()
    )
    return make_app(
        settings,
        fakes,
        _now,
        _rng,
        postgresql_kit.connection.connect,
        vendors,
        send_email,
        lifespan,
        runtime=runtime,
        drain_on_signal=True,
    )


if __name__ == "__main__":
    settings = load_settings(os.environ)
    address = urlsplit(settings.self_url)
    assert address.hostname is not None and address.port is not None, (
        f"SELF_URL needs a host and a port, got {settings.self_url!r}"
    )
    uvicorn.run(
        "mor.web.serve:create_app",
        factory=True,
        host=address.hostname,
        port=address.port,
        reload=settings.environment != Environment.PROD,
        reload_dirs=[str(SOURCE)],
    )
