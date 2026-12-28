# 10: merchant API and shop admin pages

Paths are `src/mor/web/` unless given. Net = lines after helper, imports and calls; estimates, nothing was applied or run against tests.

## A. Findings: src

1. **`api.py`: one maker for each repeated error (-60, high).**
   - `_not_found(message: str, param: str = "id") -> ApiError` replaces seven spelled-out 404s: 161, 168, 175 (constants), 274, 367, 531 (locals), 434 (`param="order_id"`). About -32.
   - `_invalid_field(message: str, param: str | None = None) -> ApiError` replaces six spelled-out 400s in the three lists: the query's 566, 693, 777 and `starting_after`'s 580, 707, 791. About -28.
   - Same bytes out. Do not route the queries through `decode`: it strips the "- at `$.x`" and fills `param`, which changes the answer.

2. **`shop_html.py` and siblings: `hidden(name, value)` and one one-button form (-25, medium).**
   - `staff_merchants.py:198 _hidden(name, value)` already is the helper. Move it to the shared page helpers. My multi-line sites: shop_html 293, 681; shop_orders_html 225; shop_quantities_html 42. One-line sites: shop_html 817, shop_quantities_html 40, shop_storefront_html 81.
   - `one_button(action: str, words: str, spoken: str, *held: Child) -> Html`: a quiet POST form with one button and its `aria-label`. Sites: shop_html 815 (remove box), shop_orders_html 167 (cancel) and 220 (sell again), shop_quantities_html 63 (`_take_back`). Four forms that differ only in those values. No flags needed.

3. **`api.py`: the idempotency claim (-20, high).** The same claim and match stands at 234-247, 416-425, 494-507, 653-662, 832-845.
   ```python
   async def _answered_before(
       conn, merchant_id, key, endpoint: str, sent: msgspec.Struct, now
   ) -> Response | None:
       """The answer to a replay or a reused key; None: the key is claimed."""
   ```
   Each site becomes a call and `if answered is not None: return answered`. The order (look up, claim, work) stays visible. Neither early return has written anything, as now. I would NOT merge authentication, key and decoding too: with a record for the result that saves about 4 lines.

4. **`create_estimate` builds the quote request that checkout builds (-17, high).** api.py:994-1012 equals `mor/checkout/flow.py:167 _quote_request` but for its inputs. Make that one public, taking `lines: tuple[SoldLine, ...], parcel, ship_from, country, now`; its only caller is flow.py:295. Clearer too: an estimate and a checkout then cannot price from different facts.

5. **`list_on_marketplace` and "no_storefront" (-9, medium; src outside my area).** `NotMoved("no_storefront")` cannot happen: `connect_shop` calls `shop_came` (mor/shops/store.py:368), which inserts the storefront in the same transaction (mor/storefront/store.py:246-251), and nothing deletes one. `shop_storefront.page` already asserts this (:86).
   - `list_on_marketplace` (mor/storefront/settings.py:89) becomes a plain UPDATE returning None; the match at shop_storefront.py:180-184, commented "impossible", goes with two imports.
   - `go_live` (:59) and `pause` (:77) assert, and the reason leaves the Literal.
   - Check first that tests/flow/storefront_actions.py:188-191 only picks merchants with a storefront; no test names the reason.

6. **`Entering` carries `actor` (-8, high).** `actor = actor_of(entering.visitor.opened)` is in every form: shop_pages 295, 324, 357, 391, 430, 478, 501; shop_orders 131, 181, 211; shop_storefront 115, 141, 161; shop_quantities 93. Set it once in `read_entering` (shop_pages:248). `post_ask` (534) does not enter and keeps its call. Step 9 (Haravan) seam: neutral, `actor_of` stays the one place that names the person.

7. **shop_pages countries (-8, high).** Use `api_wire.Country` (a `CountryCode`; `shop_storefront.py:39` already takes `Email` from there) for the local `Country` (:101). `_country` (:278) and the `CountryCode(...)` calls at 365 and 532 go. `_is_country` (:268) becomes `code is None or code in country_names(await market_in_force(conn))`: the function that fills the select (shop_html:260), and empty without a market. I checked that `msgspec.convert` accepts this type.

8. **`refusal_error` (api_estimates.py:124) (-6, high).** Two equal `ApiError`s but for status and type: `status=503 if refusal.ours else 422`, and the same for `type`.

9. **`RefundLineOut` (api_wire:854) and `ReturnLineOut` (api_return_wire:26) are the same record (-5, high).** Keep one, `UnitsOut`, in `api_return_wire`, which `api_wire` already imports. Same JSON.

10. **shops.py:70-80 use `api_wire.json_response` (-5, high).** Same bytes and media type. Step 9 seam: untouched.

11. **webhooks.py:153-156 use `shop_session.parse_app_id` (-3, high).** The same parse of the same path parameter.


### Tests

13. **`settings_at(url: str, environment: Environment = ENV) -> Settings` in tests/helpers.py (-95, high; mostly outside my area).** The same six fields, all with `http://mor`, `http://psp.mor` and `KEYS`: test_merchant_api 128, 878; test_seed ×9 (56-325); test_sandbox 37; test_csp 55; test_staff_markets 60; test_settling 192; test_wake 114; helpers 239. test_config stays, as it tests the values.

14. **tests/api/test_merchant_api.py: two callers over `_call` (-75, medium).**
    - `_sell(url, key, rng, sent=SESSION, idempotency_key="k-1")`: 17 of the 18 POSTs to `/v1/checkout_sessions`; the race at 461 keeps `_call`. About -33.
    - `_ask_estimate(url, key, rng, country, line=LINE, environment=...)`: 9 POSTs to `/v1/estimates`, mostly 7-9 lines each. About -42.

15. **Same file: the carrier account at 616-627 and 672-683 is identical (-9, high).** One local helper.

16. **Drop the session half of `test_a_merchant_without_a_ship_from_address_cannot_sell` (731-735, 746-748) (-8, high).** Still covered by :351 (assertions at 366-370). Mutation: remove `if await ship_from_in_force(...) is None` from `create_checkout_session` (api.py:253); :366 then answers 201 and `_error` fails. The 422 is of the shared constant, which the estimate half still asserts. The estimate half is unique: keep it.

17. **Drop tests/storefront/test_storefronts.py:149 `test_a_merchant_says_whether_the_marketplace...` (-15, high; outside my area).** Still covered by test_settling.py:140, which sets it true, then false, and reads both back. Mutation: `marketplace_listed = true` in the UPDATE fails its last assertion. The `False` case of the dropped test cannot fail that way: the column starts false.

## B. Uncertain

- **`ApiError.type` defaulting to `INVALID_REQUEST`** (about -22): it is spelled in some 28 places, 21 of them in api_wire. Unknown: whether you want an error's type explicit at each site. I lean to leaving it.
- **`ParcelIn` / `ParcelOut`** (-8): the same four fields. `ReturnAddress` is one record both ways already. The JSON is the same, but the output record would carry input limits.

## C. Patterns and shared packages

- `_grid`: my copy is the public `grid` (shop_html:211). `_need_text`: shop_html:372; its words are the merchant's, staff_products:151's are ours, so do not merge.
- Hidden inputs: more than 30 in src/mor/web, several of 5-7 lines (staff_quote_html, staff_refunds, staff_products, sandbox). fruggals writes them too (src/admin_pages/forms.py, src/pages/auth.py), so `hidden` could live in `html-builder`.
- "Something to read, and no NUL" is one pattern at api_wire:168, api_dispute_wire:21, shop_pages:97; the one-line variant is at shop_storefront:56 and staff_merchants:82. No lines saved.

## D. Rightly left alone

- The three webhook handlers: a merge needs three callbacks per vendor kind.
- `x_shown` / `x_out` pairs: the bytes are stored for replays.
- `_open_first` / `_open_again`: different locks and different answers to a vendor failure. Step 9 will use both.
- `_say` in shop_quantities with its two forms: the split keeps an empty field from taking a number back.
- The API property tests, and both prod estimate tests (a fee placeholder and a window placeholder are different rules).

## E. Totals

- Read in full: all of the listed src files (6,573 lines) and tests/api (1,257). Nothing in the area was left out. Outside it I read only what a proof needed.
- High confidence: **src about -132** (1, 3, 4, 6-11); **tests about -127** (13, 15, 16, 17). Medium adds src -34 (2, 5) and tests -75 (14).

**Likely bugs**
- **A NUL in the merchant API's text gives a 500.** `Text`, `merchant_sku`, `merchant_reference` and `Url` (api_wire:89, 91, 113, 131) have no NUL rule, unlike `RejectIn`, `StatementIn` and `Email`. I decoded a line named `"a\u0000b"`: accepted. psycopg refuses such text with `DataError` as it is bound, and `src` catches no `DataError`. So a session with one raises in `create_session`, and one in a SKU raises in `classifications_of`, estimates too. Not run end to end.
- **The same through `parse_address`** (mor/checkout/addresses.py): I called it with a NUL in the name and it returned an `Address`. So `POST /v1/merchant/returns` is open to it, and probably the buyer's address form, which I did not trace. A fix belongs there once.

**Tests that cannot fail**: none found. One claims too much: test_api_properties.py:1-12 says "every body the API takes", but `_decodes_or_refuses` (:85) leaves out `CancelIn`, `ApproveIn`, `RejectIn`, `StatementIn` and `SettingsIn`. Add them to the tuple.
