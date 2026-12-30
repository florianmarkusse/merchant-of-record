"""The one place that picks a shop platform's module. Every call first checks that
this environment may use the app's kind (`mor.provider_accounts`)."""

import random
from datetime import datetime

import httpx2

from mor.config import Environment
from mor.ids import ShopDomain, ShopProductId, ShopTopic
from mor.provider_accounts import require_allowed
from mor.shops import bigcommerce, dev_client, magento, shopify, woocommerce
from mor.shops.port import (
    AccessGranted,
    AccessRequest,
    AccessResult,
    AdminFrame,
    BrandResult,
    OtherNotice,
    PageResult,
    ProductResult,
    ProfileResult,
    RetryHeader,
    SessionRefused,
    ShopBrand,
    ShopNotice,
    ShopProfile,
    SignedRequest,
    StaticProbeRequest,
    WebhookHeaders,
)
from mor.shops.records import OpenedShop, ShopApp, ShopPlatform


async def ask_access(
    http: httpx2.AsyncClient,
    environment: Environment,
    app: ShopApp,
    shop_domain: ShopDomain,
    request: AccessRequest,
    now: datetime,
    rng: random.Random,
) -> AccessResult:
    require_allowed(environment, app.kind, f"shop app {app.name}")
    match app.platform:
        case ShopPlatform.FAKE:
            return await dev_client.ask_access(http, app, shop_domain, request)
        case ShopPlatform.SHOPIFY:
            return await shopify.ask_access(http, app, shop_domain, request)
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            if not isinstance(request, StaticProbeRequest):
                raise AssertionError(request)
            profile = await read_shop(
                http, environment, app, shop_domain, request.token, now, rng
            )
            if not isinstance(profile, ShopProfile):
                return profile
            return AccessGranted(token=request.token, lasts=None, refresh_token=None)


async def read_shop(
    http: httpx2.AsyncClient,
    environment: Environment,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    now: datetime,
    rng: random.Random,
) -> ProfileResult:
    require_allowed(environment, app.kind, f"shop app {app.name}")
    match app.platform:
        case ShopPlatform.FAKE:
            return await dev_client.read_shop(http, app, shop_domain, access_token)
        case ShopPlatform.SHOPIFY:
            return await shopify.read_shop(http, app, shop_domain, access_token)
        case ShopPlatform.BIGCOMMERCE:
            return await bigcommerce.read_shop(http, app, shop_domain, access_token)
        case ShopPlatform.MAGENTO:
            return await magento.read_shop(
                http, app, shop_domain, access_token, now, rng
            )
        case ShopPlatform.WOOCOMMERCE:
            return await woocommerce.read_shop(http, app, shop_domain, access_token)


async def read_brand(
    http: httpx2.AsyncClient,
    environment: Environment,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    now: datetime,
    rng: random.Random,
) -> BrandResult:
    require_allowed(environment, app.kind, f"shop app {app.name}")
    match app.platform:
        case ShopPlatform.FAKE:
            return await dev_client.read_brand(http, app, shop_domain, access_token)
        case ShopPlatform.SHOPIFY:
            return await shopify.read_brand(http, app, shop_domain, access_token)
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            return ShopBrand(logo_url=None, brand_color=None)


async def read_product(
    http: httpx2.AsyncClient,
    environment: Environment,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    platform_product_id: ShopProductId,
    now: datetime,
    rng: random.Random,
) -> ProductResult:
    require_allowed(environment, app.kind, f"shop app {app.name}")
    match app.platform:
        case ShopPlatform.FAKE:
            return await dev_client.read_product(
                http, app, shop_domain, access_token, platform_product_id
            )
        case ShopPlatform.SHOPIFY:
            return await shopify.read_product(
                http, app, shop_domain, access_token, platform_product_id
            )
        case ShopPlatform.BIGCOMMERCE:
            return await bigcommerce.read_product(
                http, app, shop_domain, access_token, platform_product_id
            )
        case ShopPlatform.MAGENTO:
            return await magento.read_product(
                http, app, shop_domain, access_token, platform_product_id, now, rng
            )
        case ShopPlatform.WOOCOMMERCE:
            return await woocommerce.read_product(
                http, app, shop_domain, access_token, platform_product_id
            )


async def read_page(
    http: httpx2.AsyncClient,
    environment: Environment,
    app: ShopApp,
    shop_domain: ShopDomain,
    access_token: str,
    page: str | None,
    now: datetime,
    rng: random.Random,
) -> PageResult:
    """A page of the shop's products; the first one for None."""
    require_allowed(environment, app.kind, f"shop app {app.name}")
    match app.platform:
        case ShopPlatform.FAKE:
            return await dev_client.read_page(
                http, app, shop_domain, access_token, page
            )
        case ShopPlatform.SHOPIFY:
            return await shopify.read_page(http, app, shop_domain, access_token, page)
        case ShopPlatform.BIGCOMMERCE:
            return await bigcommerce.read_page(
                http, app, shop_domain, access_token, page
            )
        case ShopPlatform.MAGENTO:
            return await magento.read_page(
                http, app, shop_domain, access_token, page, now, rng
            )
        case ShopPlatform.WOOCOMMERCE:
            return await woocommerce.read_page(
                http, app, shop_domain, access_token, page
            )


def image_origins() -> tuple[str, ...]:
    """Where the platforms keep their shops' pictures, for the policy of our
    storefronts. The fake shows none."""
    return (shopify.IMAGE_ORIGIN, "https://*.bigcommerce.com")


# What a shop sends us, and what we sign: pure, no environment check.


def read_session(
    app: ShopApp, session_token: str, now: datetime
) -> OpenedShop | SessionRefused:
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.read_session(app, session_token, now)
        case ShopPlatform.SHOPIFY:
            return shopify.read_session(app, session_token, now)
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            return SessionRefused("no embedded sessions")


def admin_frame(app: ShopApp, shop: str) -> AdminFrame | None:
    """For the shop that a page's address names; None if it is no shop's address. The
    address proves nothing: only a session says which shop opened our app."""
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.admin_frame(app, shop)
        case ShopPlatform.SHOPIFY:
            return shopify.admin_frame(shop)
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            return None


def retry_header(app: ShopApp) -> RetryHeader:
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.RETRY
        case ShopPlatform.SHOPIFY:
            return shopify.RETRY
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            return RetryHeader("X-Unused-Retry", "1")


def reads_brand(app: ShopApp) -> bool:
    """Whether the platform tells a shop's logo and color, for `read_brand`."""
    match app.platform:
        case ShopPlatform.FAKE | ShopPlatform.SHOPIFY:
            return True
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            return False


def product_address(
    app: ShopApp,
    shop_domain: ShopDomain,
    platform_product_id: ShopProductId,
    *,
    in_admin: bool,
) -> str | None:
    """Where the merchant finds a product in its admin. `in_admin`: for a link out of
    our frame there. None: such a link is all the platform gives us."""
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.product_address(app, shop_domain, platform_product_id)
        case ShopPlatform.SHOPIFY:
            return shopify.product_address(platform_product_id) if in_admin else None
        case ShopPlatform.BIGCOMMERCE:
            return f"https://store-{shop_domain}.mybigcommerce.com/manage/products/{platform_product_id}/edit"
        case ShopPlatform.MAGENTO:
            return magento.product_address(shop_domain, platform_product_id)
        case ShopPlatform.WOOCOMMERCE:
            return woocommerce.product_address(shop_domain, platform_product_id)


def sign_request(
    app: ShopApp, shop_domain: ShopDomain, now: datetime, rng: random.Random
) -> SignedRequest:
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.sign_request(app, shop_domain, now, rng)
        case ShopPlatform.SHOPIFY:
            return shopify.sign_request(app, shop_domain, now, rng)
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            raise AssertionError(app.platform)


def webhook_headers(app: ShopApp) -> WebhookHeaders:
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.HEADERS
        case ShopPlatform.SHOPIFY:
            return shopify.HEADERS
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            return WebhookHeaders(
                signature_header="X-Unused-Signature",
                shop_header="X-Unused-Shop",
                topic_header="X-Unused-Topic",
                delivery_header=None,
            )


def verify_webhook(app: ShopApp, body: bytes, signature: str | None) -> bool:
    match app.platform:
        case ShopPlatform.FAKE:
            return dev_client.verify_webhook(app, body, signature)
        case ShopPlatform.SHOPIFY:
            return shopify.verify_webhook(app, body, signature)
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            return False


def is_about_customers(app: ShopApp, topic: ShopTopic) -> bool:
    """Whether a webhook may name a shop's customer, so that its body is not kept."""
    match app.platform:
        case ShopPlatform.FAKE:
            return topic in dev_client.CUSTOMER_TOPICS
        case ShopPlatform.SHOPIFY:
            return topic in shopify.CUSTOMER_TOPICS
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            return False


def read_notice(
    platform: ShopPlatform, topic: ShopTopic, body: bytes | None
) -> ShopNotice:
    """`body` is None where we did not keep it, or deleted it."""
    match platform:
        case ShopPlatform.FAKE:
            return dev_client.read_notice(topic, body)
        case ShopPlatform.SHOPIFY:
            return shopify.read_notice(topic, body)
        case ShopPlatform.BIGCOMMERCE | ShopPlatform.MAGENTO | ShopPlatform.WOOCOMMERCE:
            return OtherNotice()
