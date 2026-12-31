"""Live view topics shared by transactional writers and SSE readers."""

from sync_kit.topics import Topic

from mor.ids import CheckoutSessionId, OrderId


def checkout_topic(session_id: CheckoutSessionId) -> Topic:
    return Topic(f"checkout:{session_id}")


def order_topic(order_id: OrderId) -> Topic:
    return Topic(f"order:{order_id}")
