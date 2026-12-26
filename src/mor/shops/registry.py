"""The one place that picks a shop platform's module. Every call first checks that
this environment may use the app's kind (`mor.provider_accounts`)."""

import random
from datetime import datetime

import httpx2

from mor.config import Environment
from mor.ids import ShopDomain, ShopTopic
from mor.provider_accounts import require_allowed
from mor.shops import dev_client
from mor.shops.port import (
    AccessRequest,
    AccessResult,
    NoticeKind,
    ProfileResult,
    SessionRefused,
    SignedRequest,
    WebhookHeaders,
)
from mor.shops.records import OpenedShop, ShopApp, ShopPlatform


async def ask_access(
    http: httpx2.AsyncClient,
    environment: Environment,
    app: ShopApp,
    shop_domain: ShopDomain,
    request: AccessRequest,
) -> AccessResult:
    require_allowed(environment, app.kind, f"shop app {app.name}")
    match app.platform:
        case ShopPlatform.FAKE:
            return await dev_client.ask_access(http, app, shop_domain, request)


async def read_shop(
    http: httpx2.AsyncClient,
    environment: Environment,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
) -> ProfileResult:
    require_allowed(environment, app.kind, f"shop app {app.name}")
    match app.platform:
        case ShopPlatform.FAKE:
            return await dev_client.read_shop(http, app, shop_domain, access_token)


# What a shop sends us, and what we sign: pure, no environment check.


def read_session(
    app: ShopApp, session_token: str, now: datetime
) -> OpenedShop | SessionRefused:
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.read_session(app, session_token, now)


def sign_request(
    app: ShopApp, shop_domain: ShopDomain, now: datetime, rng: random.Random
) -> SignedRequest:
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.sign_request(app, shop_domain, now, rng)


def webhook_headers(app: ShopApp) -> WebhookHeaders:
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.HEADERS


def verify_webhook(app: ShopApp, body: bytes, signature: str | None) -> bool:
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.verify_webhook(app, body, signature)


def notice_kind(platform: ShopPlatform, topic: ShopTopic) -> NoticeKind:
    match platform:
        case ShopPlatform.FAKE:
            return dev_client.notice_kind(topic)
