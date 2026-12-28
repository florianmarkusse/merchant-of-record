# Survey: storefront, checkout, merchants, quote and their tests

Read-only; nothing was run except one regex check. Line savings are estimates.

## A. Findings, src

1. **`checkout/flow.py:276-395` `_attempt`: one refusal path (-40, high).**
   - Three identical 10-line `_refuse(...)` calls (306, 354, 376) become one: each `match` arm sets `refusal`, a single `return await _refuse(...)` follows the `match`. "One finished meanwhile" becomes `continue`.
   - 346-353 rebuild what `no_account(account_name(asked))` (`quote/refusals.py:65`) returns: same code, words, `ours`.
   - `actor` of `_attempt` and `_refuse` is always `FLOW` (421, 457, 552): drop it.
   - `Quoted.quote_id`, `Refused.quote_id`, `Refused.code` are never read; the only reader, `web/buyer.py:311`, treats both alike. One `Decided` record is enough.
2. **`quote/shipping.py`: refusals around a surcharge (-15, high).** 425-446 and 632-653 repeat unusable / no rate / no amount. `_surcharge_exact` returns `_Taken | NotOffered`, with `code` passed in and `_unusable` checked first as now. Add `_no_rate(code, missing: FxMissing) -> NotOffered`, also used at 391 and 561 (`FxMissing` holds the same base and quote). Reasons, order, amounts unchanged.
3. **`quote/build.py:408-419, 453-464`: pass `goods: PricedGoods` to `_option` (-14, high)** in place of `rules`, `currency`, `goods_parts`, `goods_value`, `merchant_exact`. `sum(_rounded(goods_parts))` (514) equals `goods.value.amount_minor` by construction (351).
4. **`merchants/classifications.py:124-147` (-14, high).** `_NewestRow` is copied field by field into `SkuClassification`. Wrap each `DISTINCT ON` in a subselect with an OUTER `WHERE hs_code IS NOT NULL` and read `SkuClassification` directly. Inside, the filter would give a withdrawn SKU its old code back.
5. **Fields nobody reads (-13, high).** `ShippingOption.rate_card` (`build.py:157`; only `test_live_prices.py:126`), `Offer.chargeable_kg` (`shipping.py:151`; only `test_shipping_prices.py:73`, where `billed_kg == 2` still proves billing by volume), `FromCard.zone` (132), `FromCarrier.finished_at` (140), `SkuClassification.merchant_id`, `Cart.changed_at` (`storefront/records.py:55`).
6. **`lock_merchant` asserts inside, as `share_merchant` does (`merchants/store.py:123, 138`) (-12, high).** `known = ...; assert known` at `storefront/store.py:227, 244, 263`, `ship_from.py:55`, `classifications.py:90`, `return_settings.py:279`, `catalog/synced.py:99, 231`, `catalog/entering.py:44`, `shops/forgetting.py:87`; `classifying.py:114` asserts later; `categories.py:45`, `shop_prices.py:140` ignore it. `settle_merchant` (`approving.py:68`) is the one real use of False: read the merchant first for `NoSuchMerchant`, then lock and read again (`test_settling.py:335` covers it). `set_kyb_state`'s bool is never read.
7. **`quote/inputs.py:116-152` `still_open` (-12, high).** `maybe_value(conn, sql, params, LookupState)`, and with `PriceState`; two one-field records go. None still means "not requested"; same locks.
8. **`_service` (`shipping.py:846`) public as `service_of` (-10, high)**, replacing loops at `quote/inputs.py:39`, `web/staff_markets.py:506`, `seed.py:290` and the copy at `returns/flow.py:86`.
9. **Next number inside the INSERT (-10, high).** `storefront/store.py:139`, `return_settings.py:285` select it first; `ship_from.py:66`, `classifications.py:100` already use a subselect under the same lock.
10. **`storefront/carts.py:123-131, 148-156` (-8, high).** Share `_unspent(conn, row: _CartRow | None, now) -> Cart | None`; `LockedCart` becomes a `NewType` like `LockedSession` (today a subclass, which the house rules refuse).
11. **`shipping.py:227-230, 892-902` (-7, high).** Use `quote.levels.groups_of`; `_in_places` is `destination in places or not groups_of(market, destination).isdisjoint(places)`.
12. **`build.py` (-6, high).** 585-591 write `_add_once` out by hand; `_charge` takes `charge` beside `row`, always `row.charge`.
13. **`flow.py:573-579, 608-619` (-4, high).** Same expiry steps: `_expire(conn, session, now, rng)`.
14. **Small (-6, high).** `carts.py:254-257`: has_row plus assert on a row locked just above; a plain DELETE does. `checkout/addresses.py:26, 172`: every rule has a postcode pattern, so `None` is a dead branch.
15. **`checkout/quotes.py:357-371` `REFUSAL_CODES`, `_refusal_code` (-15, medium).** Only `store_refused` writes the column, from a typed `RefusalCode`; no CHECK on its values. The hand-kept tuple is a risk itself: a code added to the `Literal` but not here makes its stored quotes unreadable, and pyright does not notice. Type the row field `RefusalCode | None`.
16. **`merchants/__main__.py:68-75, 155-162, 176-187, 190-197` (-6, medium).** One `_known_merchant(conn, text) -> MerchantId | None` that prints the error.

## A. Findings, tests

1. **`QuoteRequest` spelled out (-75, high).** Ten in `test_build_quote.py` (94, 135, 155, 178, 205, 263, 280, 298, 313, 333), three in `test_quote_properties.py`, plus `_request` in `test_live_prices.py:68`. `request_to(destination, lines, parcel=BOX, on=ON)` in `tests/quote/fixtures.py`.
2. **Fake carrier account (-20 in this area, high).** Same 12-line call at `test_quote_flow.py:157`, `test_quote_concurrency.py:97`, `test_pages.py:340`: `fake_carrier(conn, now, rng)`. `tests/db/test_newest.py:78` is the same; about 15 more calls exist, arguments not compared.
3. **Storefront helpers into `tests/storefront/support.py` (-28, high).** Quoted checkout: `test_quantities.py:61`, `test_quantity_page.py:84`, `test_selling.py:68`. `_left`: `test_confirming.py:86`, `test_quantities.py:77`, `test_quantity_page.py:79`. `_set_kyb`/`_approve`: `test_settling.py:65`, `test_storefronts.py:47`.
4. **Delete `test_storefronts.py:149-160`, the marketplace setting (-14, high).** `test_settling.py:140-155` sets and clears it through the page: if `list_on_marketplace` always wrote `false`, line 150 fails; always `true`, line 155 fails.
5. **`test_build_quote.py:362-373` (-6, high).** `quote_market({...}, groups=...)` already does this parse.

Further sites of the known release helpers: `test_quantities.py:92`, `test_quantity_page.py:99`, `support.py:183-196` (about -30, not in the totals).

## B. Uncertain

- `vendor_asks.py:28-55` (-11): one `INSERT ... ON CONFLICT DO UPDATE ... WHERE asks + n <= limit RETURNING`, after `if count > limit: return False`. By reading, the limit holds as before; `tests/catalog/test_prices.py:375` tests two at once. It caps billed calls, so a decision.
- `classify`, `withdraw`, `_add` (-28): one `classify` taking `HsCode | None`; loses the name `withdraw` (two callers).
- `read_session` (-8): `session_by_id` plus a merchant comparison; moves an access check from SQL to Python.
- `session_by_id` (about -5): about a dozen callers assert not None, four handle it; a raising variant fits with the `read_address` finding.

## C. Patterns and shared packages

- 24 one-field row records in `src`. `postgresql_kit.rows` has `one_value` and `maybe_value` but no list form; `all_values(conn, sql, params, value_type)` would remove several (`quotes.py:299, 304`, `catalog/forgetting.py:26, 31`). Other projects not checked.
- `maybe_value` instead of a one-field record: `return_settings.py:182` (-5), probably some of the rest.
- Next number selected first: also `shops/store.py:252, 492`, `refunds/requests.py:216`, `catalog/boxes.py:88`, `catalog/shop_prices.py:200`; check each for a later use of the number.
- "Country, then its groups" as scopes: same four lines in `tax/line_rates.py:253`, `markets/rules.py:100`.
- `read_merchant` then assert: about 18 sites, same shape as `read_psp_account`.

## D. Rightly left alone

- `_in_quote_currency`, `MAX_BUILD_ROUNDS`, share locks in `still_open`, the second storefront read in `start_checkout`, the idempotency asserts.
- The seven asserts in `return_settings._wanted` narrow types a CHECK guarantees.
- `_offer` and `_live_offer` share three checks in a different order; merging changes the reported reason and saves nothing.
- Turning cursor blocks into `fetch_one` saves no lines.
- The two properties in `test_return_choices.py` and the prod and approval tests in `test_storefronts.py` each hold a rule directly.

## E. Totals

- Read in full: all 38 non-empty source and test files, about 12,260 lines.
- Not read in full: `design-quote.md` (first 420 of 1,029 lines, long lines cut at 600 characters), `design-storefront.md` (searched only). Callers outside the area only for proofs.
- High-confidence net: src about -171, tests about -143. Medium: about -21 more in src.

### Likely bug: digits of other scripts in an address

`checkout/addresses.py:39-74, 121-122` use `\d`, which in Python also matches Thai numerals (checked on the phone pattern). The CHECK is `phone_number ~ '^[0-9]{4,15}$'` (`migrations/0039_baseline.sql:816`; ship-from 1269). A Thai buyer typing Thai numerals should pass the parser and hit the CHECK: an error page, not a field error. That path was not run. A postcode has no CHECK, so it would be stored in Thai numerals. Fix: `[0-9]`, or normalize. `test_addresses.py:104` hides it: `isdigit()` accepts Thai numerals.

### Weak tests

- `test_storefronts.py:149` with `listed=False` cannot catch a setter that does nothing (false is the default); goes with the deletion above.
- `test_quote_properties.py:10` says the duty-paid fee is charged "exactly when" something is paid at the border; `_check` (176) tests one direction. A missing fee would pass there; `test_build_quote.py:107` catches it for one order.
