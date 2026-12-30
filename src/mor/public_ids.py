"""Ids as the API, the buyer's links and the command line show them: a
prefix and the uuid7 in hex (`cs_…`, `mer_…`). The database keeps the uuid.
uuid7 has 74 random bits, enough for a session link that is its own bearer
token. One pair of functions per id type, so a prefix cannot be put on
another kind of id."""

import uuid

from mor.ids import (
    CheckoutSessionId,
    DisputeId,
    MerchantId,
    MerchantPayoutId,
    OrderId,
    ProductId,
    PublicDisputeId,
    PublicMerchantId,
    PublicOrderId,
    PublicPayoutId,
    PublicProductId,
    PublicQuoteId,
    PublicRefundId,
    PublicReturnId,
    PublicSessionId,
    PublicShipmentId,
    PublicShopId,
    QuoteId,
    RefundId,
    ReturnRequestId,
    ShipmentId,
    ShopConnectionId,
)


_SESSION_PREFIX = "cs_"
_MERCHANT_PREFIX = "mer_"
_PRODUCT_PREFIX = "prd_"
_SHOP_PREFIX = "shop_"
_QUOTE_PREFIX = "qt_"
_ORDER_PREFIX = "ord_"
_SHIPMENT_PREFIX = "shp_"
_REFUND_PREFIX = "ref_"
_RETURN_PREFIX = "ret_"
_DISPUTE_PREFIX = "dsp_"
_PAYOUT_PREFIX = "po_"


def session_public_id(session_id: CheckoutSessionId) -> PublicSessionId:
    return PublicSessionId(f"{_SESSION_PREFIX}{session_id.hex}")


def merchant_public_id(merchant_id: MerchantId) -> PublicMerchantId:
    return PublicMerchantId(f"{_MERCHANT_PREFIX}{merchant_id.hex}")


def product_public_id(product_id: ProductId) -> PublicProductId:
    return PublicProductId(f"{_PRODUCT_PREFIX}{product_id.hex}")


def shop_public_id(connection_id: ShopConnectionId) -> PublicShopId:
    return PublicShopId(f"{_SHOP_PREFIX}{connection_id.hex}")


def quote_public_id(quote_id: QuoteId) -> PublicQuoteId:
    return PublicQuoteId(f"{_QUOTE_PREFIX}{quote_id.hex}")


def order_public_id(order_id: OrderId) -> PublicOrderId:
    return PublicOrderId(f"{_ORDER_PREFIX}{order_id.hex}")


def shipment_public_id(shipment_id: ShipmentId) -> PublicShipmentId:
    return PublicShipmentId(f"{_SHIPMENT_PREFIX}{shipment_id.hex}")


def refund_public_id(refund_id: RefundId) -> PublicRefundId:
    return PublicRefundId(f"{_REFUND_PREFIX}{refund_id.hex}")


def return_public_id(return_id: ReturnRequestId) -> PublicReturnId:
    return PublicReturnId(f"{_RETURN_PREFIX}{return_id.hex}")


def dispute_public_id(dispute_id: DisputeId) -> PublicDisputeId:
    return PublicDisputeId(f"{_DISPUTE_PREFIX}{dispute_id.hex}")


def payout_public_id(payout_id: MerchantPayoutId) -> PublicPayoutId:
    return PublicPayoutId(f"{_PAYOUT_PREFIX}{payout_id.hex}")


def parse_session_id(text: str) -> CheckoutSessionId | None:
    found = _parse(_SESSION_PREFIX, text)
    if found is None:
        return None
    return CheckoutSessionId(found)


def parse_merchant_id(text: str) -> MerchantId | None:
    found = _parse(_MERCHANT_PREFIX, text)
    if found is None:
        return None
    return MerchantId(found)


def parse_product_id(text: str) -> ProductId | None:
    found = _parse(_PRODUCT_PREFIX, text)
    if found is None:
        return None
    return ProductId(found)


def parse_shop_id(text: str) -> ShopConnectionId | None:
    found = _parse(_SHOP_PREFIX, text)
    if found is None:
        return None
    return ShopConnectionId(found)


def parse_order_id(text: str) -> OrderId | None:
    found = _parse(_ORDER_PREFIX, text)
    if found is None:
        return None
    return OrderId(found)


def parse_shipment_id(text: str) -> ShipmentId | None:
    found = _parse(_SHIPMENT_PREFIX, text)
    if found is None:
        return None
    return ShipmentId(found)


def parse_refund_id(text: str) -> RefundId | None:
    found = _parse(_REFUND_PREFIX, text)
    if found is None:
        return None
    return RefundId(found)


def parse_return_id(text: str) -> ReturnRequestId | None:
    found = _parse(_RETURN_PREFIX, text)
    if found is None:
        return None
    return ReturnRequestId(found)


def parse_dispute_id(text: str) -> DisputeId | None:
    found = _parse(_DISPUTE_PREFIX, text)
    if found is None:
        return None
    return DisputeId(found)


def parse_payout_id(text: str) -> MerchantPayoutId | None:
    found = _parse(_PAYOUT_PREFIX, text)
    if found is None:
        return None
    return MerchantPayoutId(found)


def _parse(prefix: str, text: str) -> uuid.UUID | None:
    if not text.startswith(prefix):
        return None
    hex_part = text.removeprefix(prefix)
    if len(hex_part) != 32:
        return None
    try:
        return uuid.UUID(hex=hex_part)
    except ValueError:
        return None
