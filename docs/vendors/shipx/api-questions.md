# ShipX API & integration questions

Tracking technical questions from
`ShipX_APIs_Specification_Documentation_1.14.pdf` (45 pp.) and
`ShipX_Webhook_Tracking_Status_API.pdf` (6 pp.). Also cross-references
`meeting-2026-12-02.md` §10 and `docs/design-shipments.md`.

Statuses: `sent` (in email of 20-Dec-2026 to Ngoc), `open` (hold for
follow-up / before slice 10), `answered`.

---

## Sent (20-Dec-2026)

### API-1. Base URL, sandbox environment, safe testing, and token lifecycle
- **Status:** sent (20-Dec-2026)
- **Questions:**
  1. Confirm whether `https://admin-api.sglinkapi.com/api` (observed on the platform) is the API base URL to use.
  2. Do you have a sandbox/staging environment (base URL + test token) so we can test end-to-end without creating live billable shipments?
  3. If there is no sandbox, how should we test safely?
  4. Is the emailed Bearer token long-lived/static, or does it expire (and if it expires, how do we refresh it)?
- **Evidence:** API spec lists only relative paths (`api/sgl-parcel/shipment/...`) and §2 (p. 3) refers to *"the authentication server"* without an endpoint or host URL. SGL Terms A12 charge a 10% fee on cancelled/lapsed labels, and there is no cancel endpoint.

### API-2. Upsert duplicate guard (`senderReference` vs `originId`) and cancel/void
- **Status:** sent (20-Dec-2026)
- **Questions:**
  1. On `POST api/sgl-parcel/shipment/upsert`, if a request times out and we retry it, which field acts as the duplicate guard to prevent double creation (`senderReference` or `originId`)?
  2. Confirm `senderReference` is what returns as `partnerOrderId` in the tracking webhooks.
  3. What should we pass in `originId`?
  4. Is there an API endpoint to cancel/void a shipment?
- **Evidence:** API spec p. 4 (`POST api/sgl-parcel/shipment/upsert`), p. 7 (`originId`: `Required: No`, `GUID`, *"essential and should be included... to help SGLink identify and track the quantity of goods that end-users have created through the API"*), p. 17 (`senderReference`: `Required: Yes`, max 35, *"Customer tracking number or order number"*), p. 31 (`upsert` returns `trackingNumber` + `referenceNo`, not `senderReference`). Only 5 endpoints exist (p. 2); no cancel endpoint. Webhook spec pp. 4–5 return `partnerOrderId`.

### API-3. Webhook registration, HMAC, payload formats, `statusCode`, and test triggers
- **Status:** sent (20-Dec-2026)
- **Questions:**
  1. How do we register our webhook URL and obtain/rotate the shared secret for `X-HmacSha256`?
  2. Is `X-HmacSha256` base64 or hex over the raw request body?
  3. In the webhook payload, is `timestamp` a Unix integer (seconds or ms) or ISO 8601?
  4. Does webhook `statusCode` use the same set of values as §4.3 (`GET .../statuses/{tracking_number}`)?
  5. Can we trigger webhooks manually during testing?
- **Evidence:** Webhook spec p. 3 (`X-HmacSha256` example `"RLETq4u7sWb3cssZIhsun"` is 21 chars; no registration API); p. 4 (Webhook 1 table says `long` seconds, example sends `" timestamp": "1720580387000"` and `"statusCode": "DELIVERED"`); p. 5 (Webhook 2 table says `string (ISO 8601)`, example sends `"1720580387000"`); API spec pp. 35–37 lists `"SHIPMENT_DELIVERED"`, etc.

---

## Open (for follow-up / before slice 10)

### API-4. Lookup by `senderReference` / `originId`
- **Status:** open
- **Question:** If `upsert` does *not* replay the existing `trackingNumber` on a retry with the same `senderReference`, is there any endpoint to look up a shipment by `senderReference` or `originId`?
- **Evidence:** `label` (p. 32), `statuses` (p. 34), and `details` (p. 37) all require ShipX's `tracking_number`. Only needed if `upsert` is not idempotent on `senderReference`.

### API-5. Request pickup HTTP method (`GET` vs `POST`) and `pickupUserId`
- **Status:** open
- **Question:** §4.5 (p. 41) documents `GET api/sgl-parcel/shipment/request-pickup` with a JSON request body. Should the HTTP method be `POST`? And what is `pickupUserId` (pp. 41–42)?
- **Why:** Many HTTP clients and proxies drop or reject request bodies on `GET`. Also needed for multi-shop pickup routing (`meeting-2026-12-02.md` §9).

### API-6. `upsert` schema contradictions and missing rules
- **Status:** open
- **Questions:**
  1. `categoryOfShipment` and `itemType` (p. 17) both specify `Max length: 1`, while their enum lists are full words (`"Merchandise"`, `"Document"`, `"Gift"`, `"Sample"`, `"Parcel"`) and `details` (p. 39) returns `"D"` / `"P"`. Which exact strings does `upsert` accept?
  2. `itemWeight` (p. 20) caps `QSM` at `2` kg (`0.01` to `2`), whereas the QSM rate card and proposal (p. 2) go up to `5` kg depending on country. Which limit applies, and since there is no `packageWeight` field, does `itemWeight` include packaging weight?
  3. Both `totalValue` (p. 5 example shows `0`; p. 17 `Required: Yes`) and `shipmentContentDetails[].totalAmount` (p. 27 min `0.01`) exist. Is `totalAmount` unit price or line total, must `totalValue` equal their sum, and can `itemCurrency` differ from `totalValueCurrency`?
  4. `hsCode` length is specified only for `AME` (6 chars) and `SGL` (8–10 chars) on p. 27—what length is required for `QSM`, `FSG`, `USG`, and `DSG`?
  5. Confirm exact JSON key casing on p. 6 (`MerchantProductId`, `NonStandardisedManufacturerProductId`, `StandardisedManufacturerProductId` are PascalCase while all other keys are camelCase, and p. 6 example has missing commas).

### API-7. EU mandatory product IDs, tax numbers, `senderPays`, and `enhancedLiability`
- **Status:** open
- **Questions:**
  1. `MerchantProductId` and `NonStandardisedManufacturerProductId` are marked mandatory for all 27 EU member states (pp. 27–29). Which services require them, and what should merchants without EAN/GTINs pass (internal SKU)?
  2. `iossAccountNumber` (p. 19, max 50) says *"IOSS account number, VAT, GSTNumber"*. How should non-EU scheme numbers (UK VAT, AU ARN, SG GST) be formatted so customs/carriers know which scheme it is?
  3. Which services support `senderPays` (`"Y"` / empty) and `enhancedLiability` (`"Y"` / empty) on p. 19 (omitted from the p. 5 JSON example)? Note Contract §4.6 requires a separate appendix for enhanced liability.

### API-8. SGL ANSI-only rule, address lines, label format, and multi-piece
- **Status:** open
- **Questions:**
  1. Does SGL's ANSI-only restriction (no Unicode characters, pp. 7–9, 16) apply only to `shipToAddress` or also to `shipFromAddress` (Vietnamese diacritics)?
  2. Page 8 describes `shipAddressAddressLine1` as street address (or recipient name), while p. 38's `shipToAddress` example puts the recipient name in `addressLine1` and the street address in `addressLine2`. Which layout is expected?
  3. What label format/paper size does `GET api/sgl-parcel/shipment/label/{tracking_number}` (p. 32) return (e.g. 4x6 thermal vs A4)?
  4. Are multi-piece shipments (multiple `shipmentHandlingUnits`, p. 6) supported across all services, and does `label/{tracking_number}` return a multi-page PDF?

### API-9. Vietnamese export declaration number & pre-booking fee/duty quotes
- **Status:** open
- **Questions:**
  1. Does any API response or webhook return the Vietnamese export declaration number per shipment (needed for merchant 0% export VAT and duty-free return re-import, `docs/design-shipments.md` §10), or is it only provided offline?
  2. Is there any API endpoint for live rates, FSG/UPS DDP fees, or QSM US provisional duties before calling `upsert`?
- **Evidence:** `details` response (pp. 37–40) includes `sglShipmentId` and `provider.providerTrackingNumber`, with no export declaration field.

### API-10. Polling deduplication, timezone, status typos, and webhook retries
- **Status:** open
- **Questions:**
  1. What timezone is `updatedDate` in `GET .../statuses/{tracking_number}` (e.g. `"2023-05-18T10:07:41.1630712"`, p. 34 — UTC or UTC+7)? Does each polled status item have an event ID (for deduplication like `X-Event-ID` on webhooks)?
  2. §4.3 table (p. 36) contains typos (`SHIPMENT_RECEIVERED_AT_DESTINATION`, `SHIPMENT_RETUNRED_FROM_OVERSEAS`, `SHIPMERNT_RETURNED_TO_SENDER`). Confirm exact strings emitted by the API.
  3. In webhooks (`ShipX_Webhook_Tracking_Status_API.pdf` pp. 4–6): can `dspTrackingNumber` be empty/null before Webhook 2 fires? Is `X-Event-ID` guaranteed identical across retries? What is the retry count, backoff, and duration after the 5-second timeout?
