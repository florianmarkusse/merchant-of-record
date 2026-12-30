"""Our ids and codes, one type each, so pyright refuses one where another
belongs: a `PspAccountId` passed as a `MerchantId`, a carrier's code where
a country's goes, a ledger key sent to the PSP.

A `NewType` is its base type at runtime and costs nothing. A value gets its
type where it comes into being: `MerchantId(new_uuid7(now, rng))` where it is
made, the record's field annotation where `class_row` or msgspec reads it,
the parse at an edge (a path parameter, `mor.public_ids`, a market data
file). Anywhere else it only passes through.

A bare `uuid.UUID` is left to the generic messaging code (an aggregate or a
message of any kind); the `typed-ids` ast-grep rule
refuses it elsewhere, as it does a bare `str` named `…_id`. Nothing marks any
other `str` as a code: name it here, annotate it, and add its name to
`ast-grep/rules/typed-domain-codes.yml`, which refuses `str` for the names it
lists. The fakes stay untyped, as the vendors they stand for speak plain
strings.

Each uuid id is named after its table, whatever a local calls it. Which of
two came first is never read from an id: two made from one `now` sort by
chance, and "newest" is a number given under a lock.
"""

import random
import uuid
from datetime import UTC, datetime, timedelta
from typing import NewType


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
RANDOM_BITS = 74


def new_uuid7(now: datetime, rng: random.Random) -> uuid.UUID:
    """A uuid7 (RFC 9562): 48 bits of milliseconds from `now`, then 74 bits
    of `rng`, around the version and the variant. From an entry point's
    `random.SystemRandom()` those 74 are unguessable, which a link that is its
    own bearer token counts on (`mor.public_ids`); from a test's source the
    id replays."""
    milliseconds = (now - _EPOCH) // timedelta(milliseconds=1)
    drawn = rng.getrandbits(RANDOM_BITS)
    high = drawn >> 62
    low = drawn & ((1 << 62) - 1)
    return uuid.UUID(int=milliseconds << 80 | 7 << 76 | high << 64 | 0b10 << 62 | low)


# Merchants
MerchantId = NewType("MerchantId", uuid.UUID)
MerchantShipFromId = NewType("MerchantShipFromId", uuid.UUID)
MerchantReturnSettingsId = NewType("MerchantReturnSettingsId", uuid.UUID)
MerchantReturnChoiceId = NewType("MerchantReturnChoiceId", uuid.UUID)
MerchantBoxSetId = NewType("MerchantBoxSetId", uuid.UUID)
SkuClassificationId = NewType("SkuClassificationId", uuid.UUID)

# People who sign in to us
PersonId = NewType("PersonId", uuid.UUID)
MerchantHostId = NewType("MerchantHostId", uuid.UUID)
SignInCodeId = NewType("SignInCodeId", uuid.UUID)
StaffSignInCodeId = NewType("StaffSignInCodeId", uuid.UUID)

# The catalog
ProductId = NewType("ProductId", uuid.UUID)
VariantId = NewType("VariantId", uuid.UUID)
StockPoolId = NewType("StockPoolId", uuid.UUID)
MakerId = NewType("MakerId", uuid.UUID)
ProductClassificationId = NewType("ProductClassificationId", uuid.UUID)
ClassificationSuggestionId = NewType("ClassificationSuggestionId", uuid.UUID)

# Provider accounts, one kind per vendor port
PspAccountId = NewType("PspAccountId", uuid.UUID)
PspRouteId = NewType("PspRouteId", uuid.UUID)
CarrierAccountId = NewType("CarrierAccountId", uuid.UUID)
DutyVendorAccountId = NewType("DutyVendorAccountId", uuid.UUID)

# Shops our app is installed in
ShopAppId = NewType("ShopAppId", uuid.UUID)
ShopConnectionId = NewType("ShopConnectionId", uuid.UUID)
ShopInboxId = NewType("ShopInboxId", uuid.UUID)
CatalogRunId = NewType("CatalogRunId", uuid.UUID)

# Storefronts
StorefrontId = NewType("StorefrontId", uuid.UUID)
CartId = NewType("CartId", uuid.UUID)
StorefrontQuantityId = NewType("StorefrontQuantityId", uuid.UUID)
StorefrontSlug = NewType("StorefrontSlug", str)  # its name in its address

# Market data
MarketLoadId = NewType("MarketLoadId", uuid.UUID)

# Checkout and quotes
CheckoutSessionId = NewType("CheckoutSessionId", uuid.UUID)
CheckoutAddressId = NewType("CheckoutAddressId", uuid.UUID)
QuoteId = NewType("QuoteId", uuid.UUID)
DutyLookupId = NewType("DutyLookupId", uuid.UUID)
ShippingPriceLookupId = NewType("ShippingPriceLookupId", uuid.UUID)

# Payments, orders, invoices
PaymentAttemptId = NewType("PaymentAttemptId", uuid.UUID)
PspInboxId = NewType("PspInboxId", uuid.UUID)
PspRequestId = NewType("PspRequestId", uuid.UUID)
OrderId = NewType("OrderId", uuid.UUID)
OrderCopyId = NewType("OrderCopyId", uuid.UUID)  # an order in its merchant's shop
OrderCopyRequestId = NewType("OrderCopyRequestId", uuid.UUID)
RefundId = NewType("RefundId", uuid.UUID)
RefundRequestId = NewType("RefundRequestId", uuid.UUID)
InvoiceId = NewType("InvoiceId", uuid.UUID)
CreditNoteId = NewType("CreditNoteId", uuid.UUID)
DisputeId = NewType("DisputeId", uuid.UUID)
DisputeAnswerId = NewType("DisputeAnswerId", uuid.UUID)

# Goods sent back
ReturnRequestId = NewType("ReturnRequestId", uuid.UUID)

# Shipments
ShipmentId = NewType("ShipmentId", uuid.UUID)
CarrierRequestId = NewType("CarrierRequestId", uuid.UUID)
CarrierInboxId = NewType("CarrierInboxId", uuid.UUID)
# From 1 per shipment
CorrectionNumber = NewType("CorrectionNumber", int)

# What the carriers bill
CarrierInvoiceInboxId = NewType("CarrierInvoiceInboxId", uuid.UUID)
CarrierInvoiceId = NewType("CarrierInvoiceId", uuid.UUID)
CarrierInvoiceLineId = NewType("CarrierInvoiceLineId", uuid.UUID)
VarianceCaseId = NewType("VarianceCaseId", uuid.UUID)

# Settlement
SettlementLineId = NewType("SettlementLineId", uuid.UUID)
SettlementPayoutId = NewType("SettlementPayoutId", uuid.UUID)
SettlementExceptionId = NewType("SettlementExceptionId", uuid.UUID)

# The bank
BankAccountId = NewType("BankAccountId", uuid.UUID)
BankInboxId = NewType("BankInboxId", uuid.UUID)
BankEntryId = NewType("BankEntryId", uuid.UUID)

# Paying merchants
MerchantPayoutTermsId = NewType("MerchantPayoutTermsId", uuid.UUID)
MerchantPayoutDestinationId = NewType("MerchantPayoutDestinationId", uuid.UUID)
MerchantPayoutRunId = NewType("MerchantPayoutRunId", uuid.UUID)
MerchantPayoutId = NewType("MerchantPayoutId", uuid.UUID)
ReserveHoldId = NewType("ReserveHoldId", uuid.UUID)
PayoutInstructionId = NewType("PayoutInstructionId", uuid.UUID)
PayoutConversionId = NewType("PayoutConversionId", uuid.UUID)
RailAccountId = NewType("RailAccountId", uuid.UUID)
RailInboxId = NewType("RailInboxId", uuid.UUID)

# Ledger
JournalEntryId = NewType("JournalEntryId", uuid.UUID)

# The probe (`python -m mor.probe`)
ProbeId = NewType("ProbeId", uuid.UUID)

# Codes, from market data, merchants and buyers
CountryCode = NewType("CountryCode", str)  # ISO 3166-1 alpha-2: `SG`
GroupCode = NewType("GroupCode", str)  # a group of countries: `EU`, `ASEAN`
CarrierCode = NewType("CarrierCode", str)  # `dhl_express`
ServiceCode = NewType("ServiceCode", str)  # a carrier's service
HsCode = NewType("HsCode", str)  # digits only, 2 to 10: a code or a prefix
MerchantSku = NewType("MerchantSku", str)  # the merchant's own product code
DialCode = NewType("DialCode", str)  # a phone's country calling code: `+66`
GoodsCategory = NewType("GoodsCategory", str)  # a category of goods: `apparel`
LanguageCode = NewType("LanguageCode", str)  # ISO 639-1: `en`
RateCardCode = NewType("RateCardCode", str)  # one of a service's rate cards
ZoneCode = NewType("ZoneCode", str)  # a zone, as its rate card names it
DutyVendorName = NewType("DutyVendorName", str)  # who sells duty rates: `zonos`

# Who made a change (`mor.audit`), and a merchant's API key: its public part
ActorId = NewType("ActorId", str)
ApiKeyId = NewType("ApiKeyId", str)

# Our own company, as invoices name it
EntityCode = NewType("EntityCode", str)  # `SellingEntity.code`
InvoiceSeriesCode = NewType("InvoiceSeriesCode", str)  # `INV`, `CN`
TaxNumber = NewType("TaxNumber", str)  # what a tax authority registers us under

# Ids as the API and the buyer's links show them (`mor.public_ids`)
PublicMerchantId = NewType("PublicMerchantId", str)  # `mer_…`
PublicProductId = NewType("PublicProductId", str)  # `prd_…`
PublicShopId = NewType("PublicShopId", str)  # `shop_…`, of a connection
PublicSessionId = NewType("PublicSessionId", str)  # `cs_…`
PublicQuoteId = NewType("PublicQuoteId", str)  # `qt_…`
PublicOrderId = NewType("PublicOrderId", str)  # `ord_…`
PublicShipmentId = NewType("PublicShipmentId", str)  # `shp_…`
PublicRefundId = NewType("PublicRefundId", str)  # `ref_…`
PublicReturnId = NewType("PublicReturnId", str)  # `ret_…`
PublicDisputeId = NewType("PublicDisputeId", str)  # `dsp_…`
PublicPayoutId = NewType("PublicPayoutId", str)  # `po_…`

# A shop platform's names for a shop, its people and its webhooks
ShopDomain = NewType("ShopDomain", str)  # a shop's permanent address there
ShopClientId = NewType("ShopClientId", str)  # our app, as the platform names it
ShopSigningKeyId = NewType("ShopSigningKeyId", str)  # our key, as it names that
ShopPersonId = NewType("ShopPersonId", str)  # who opened our app
ShopDeliveryId = NewType("ShopDeliveryId", str)  # one webhook, retries included
ShopTopic = NewType("ShopTopic", str)  # what a webhook is about
ShopProductId = NewType("ShopProductId", str)  # a product, as the platform names it
ShopVariantId = NewType("ShopVariantId", str)
ShopItemId = NewType("ShopItemId", str)  # what its variants' stock is counted of
ShopOrderId = NewType("ShopOrderId", str)  # an order there, copied from ours
ExtensionRequestId = NewType("ExtensionRequestId", str)  # one press at a shop's cart
HostName = NewType("HostName", str)  # a merchant's own address, without a port
DnsLabel = NewType("DnsLabel", str)  # what its record points to, below our domain
BrandColor = NewType("BrandColor", str)  # a shop's own, `#1d5fd1`, in lower case

# The PSP's ids for what it reports
PspPaymentId = NewType("PspPaymentId", str)
PspRefundId = NewType("PspRefundId", str)
PspDisputeId = NewType("PspDisputeId", str)
PspPayoutId = NewType("PspPayoutId", str)
PspLineId = NewType("PspLineId", str)
PspEventId = NewType("PspEventId", str)

# The carrier's ids for a label it made and for what happens to it
TrackingNumber = NewType("TrackingNumber", str)
ExportDeclarationNo = NewType("ExportDeclarationNo", str)
CarrierEventId = NewType("CarrierEventId", str)

# What the carrier's invoices call themselves and what they charge for
CarrierInvoiceNo = NewType("CarrierInvoiceNo", str)
CarrierChargeCode = NewType("CarrierChargeCode", str)  # `FF`, a fuel surcharge

# The bank's id for an entry it shows
BankTransactionId = NewType("BankTransactionId", str)

# The payout rail's ids for a transfer, for what happens to it and for a conversion
RailTransferId = NewType("RailTransferId", str)
RailConversionId = NewType("RailConversionId", str)
RailEventId = NewType("RailEventId", str)

# Idempotency keys, one type per space they are unique in
JournalKey = NewType("JournalKey", str)  # journal_entry.idempotency_key
ApiIdempotencyKey = NewType("ApiIdempotencyKey", str)  # a merchant's header
PspIdempotencyKey = NewType("PspIdempotencyKey", str)  # what we send the PSP
CarrierIdempotencyKey = NewType("CarrierIdempotencyKey", str)  # to a carrier
RailIdempotencyKey = NewType("RailIdempotencyKey", str)  # to a payout rail
