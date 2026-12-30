"""The migrated schema keeps the Storage rules of the shared conventions
(postgresql.md, Schema Test). The fakes' schema is held to the same rules."""

import asyncio
from types import MappingProxyType
from typing import Final

from schema_check.postgresql import ExpectedEnum, assert_postgresql_schema_async

from mor.db.connect import connect
from mor.db.enums import DATABASE_ENUMS


ALLOWED_BLOBS: Final = MappingProxyType[str, str](
    {
        "api_idempotency.request_sha256": "SHA-256 digest of the request body",
        "api_idempotency.response": "cached raw HTTP response bytes for replay",
        "api_key.secret_sha256": "SHA-256 digest of the API key secret",
        "bank_inbox.body": "raw inbound bank payload bytes",
        "cart.token_digest": "SHA-256 digest of the buyer's cart cookie",
        "carrier_inbox.body": "raw inbound carrier webhook bytes",
        "carrier_invoice_inbox.body": "raw uploaded carrier invoice file",
        "fake_vendor.carrier_shipment.commercial_invoice": "generated PDF bytes",
        "fake_vendor.carrier_shipment.label": "generated shipping label PDF bytes",
        "merchant_payout_destination.account_number": "sealed (`mor.sealed`)",
        "outbox.payload": "versioned JSON fact payload (messaging.md)",
        "psp_inbox.body": "raw inbound PSP webhook bytes",
        "rail_inbox.body": "raw inbound payout rail bytes",
        "shop_app.client_secret": "sealed secret (`mor.sealed`)",
        "shop_app.signing_key": "sealed secret (`mor.sealed`)",
        "shop_connection.access_token": "sealed secret (`mor.sealed`)",
        "shop_connection.refresh_token": "sealed secret (`mor.sealed`)",
        "shop_checkout.request_sha256": "SHA-256 digest of the request",
        "shop_connection.extension_key": "sealed secret (`mor.sealed`)",
        "shop_connection.write_key": "sealed secret (`mor.sealed`)",
        "shop_inbox.body": "raw inbound shop webhook bytes",
        "sign_in_session.token_sha256": "SHA-256 digest of the session's token",
        "staff_session.token_sha256": "SHA-256 digest of the staff session's token",
        "staff_totp.secret_sealed": "sealed TOTP secret (`mor.sealed`)",
        "shipment_document.body": "stored shipping label / invoice PDF bytes",
    }
)
ALLOWED_FLOATS: Final = MappingProxyType[str, str](
    {
        "carrier_invoice.gap_denominator": "exact denominator",
        "carrier_invoice.gap_numerator": "exact numerator",
        "carrier_invoice.stated_denominator": "exact denominator",
        "carrier_invoice.stated_numerator": "exact numerator",
        "carrier_invoice_charge.exact_denominator": "exact denominator",
        "carrier_invoice_charge.exact_numerator": "exact numerator",
        "carrier_invoice_clearing.exact_denominator": "exact denominator",
        "carrier_invoice_clearing.exact_numerator": "exact numerator",
        "carrier_invoice_clearing.rate_denominator": "exact rate's denominator",
        "carrier_invoice_clearing.rate_numerator": "exact rate's numerator",
        "quote_part.exact_denominator": "exact rational denominator for quote parts",
        "quote_part.exact_numerator": "exact rational numerator for quote parts",
        "dispute_decision.rate_denominator": "exact rate's denominator",
        "dispute_decision.rate_numerator": "exact rate's numerator",
        "merchant_payout_part.rate_denominator": "exact rate's denominator",
        "merchant_payout_part.rate_numerator": "exact rate's numerator",
        "payout_conversion.rate_denominator": "exact rate's denominator",
        "payout_conversion.rate_numerator": "exact rate's numerator",
        "payout_conversion.reference_denominator": "exact rate's denominator",
        "payout_conversion.reference_numerator": "exact rate's numerator",
        "refund.rate_denominator": "exact rate's denominator",
        "refund.rate_numerator": "exact rate's numerator",
        "variance_decision.rate_denominator": "exact rate's denominator",
        "variance_decision.rate_numerator": "exact rate's numerator",
    }
)


def test_migrated_schema_holds_storage_rules(database_url: str) -> None:
    expected_enums: list[ExpectedEnum] = []
    for enum in DATABASE_ENUMS:
        expected_enums.append(
            ExpectedEnum(name=enum.name, values=[*enum.members, *enum.retired])
        )

    async def body() -> None:
        async with await connect(database_url) as conn:
            await assert_postgresql_schema_async(
                conn,
                schemas=("public", "fake_vendor"),
                enum_schemas=("public",),
                expected_enums=expected_enums,
                allowed_blobs=ALLOWED_BLOBS,
                allowed_floats=ALLOWED_FLOATS,
            )

    asyncio.run(body())
