# 06 shops and catalog

Area: `src/mor/{shops,catalog}`, `tests/{shops,catalog}`. Line savings are estimates counted by eye. Nothing was run or changed. No high finding touches Haravan (plan step 9).

## A. Findings: src

**1. One "shop we hold a token for", and one end for a read without an answer: about -40, high.**
- Three effects do the same work: `syncing.py:146-190, 242-263`, `comparing.py:250-258, 319-330, 398-419`, `branding.py:44-51, 85-95, 115-133`.
- `ReadCall`, `PageCall` and `BrandCall` share five fields (app, connection_id, shop_domain, access_number, token). Each prepare repeats `read_app` + assert + the copy.
- Each complete repeats the arms for Unavailable/OutcomeUnknown, UndecodableBody and AccessRefused, with the same texts. Only the actor differs.
- Sketch, beside `doubt_refused_access`:
  - `HeldShop` (those five fields)
  - `held_shop(conn, secret_keys, connection) -> HeldShop | None` (None without access)
  - `no_answer(conn, secret_keys, shop, failed: CallFailure | AccessRefused, actor, now, rng) -> RetryLater`, which absorbs `doubt_refused_access`
- `BrandCall` becomes `HeldShop`; the other two become `(shop, page)` and `(shop, platform_product_id)`. RateLimited stays in each complete, as it differs.
- Keep `prepare_page`'s order: still-due check first, then access None.
- `tests/test_coverage_ledger.py:147` names `doubt_refused_access`. `tests/storefront/test_brands.py:181,195` and `tests/shops/test_forgetting.py:363,444` name the call types.

**2. `write_product` builds a whole `Product` for two fields: about -42, high.**
- `synced.py:49-56, 193-217` re-reads material, origin, weight and maker, then builds a `Product` only for `suggest_merchant_code`. That uses only `product.id` and the variants' codes (`suggestions.py:39-64`).
- Change it to `suggest_merchant_code(conn, product_id, variants, now, rng)`, with `merchant_codes(variants)`. `_KeptRow`, the query, the assert and the record go.
- Other callers: `seed.py:925`, `tests/web/page_states.py:1005`, five in `test_classifying.py`, and `evidence_of` for `merchant_codes`.

**3. Two reads repeated in `complete_read`: about -20, high.**
- `share_connection` (`syncing.py:267`) already returns `merchant_id`, but it is dropped and `_merchant_of` (312-321) asks again at 272 and 293. Use its result and delete `_merchant_of`.
- `_is_named` (304) and the `read_digest` query (282) read one row by one key. Use one `fetch_one`: None is stale, else compare the digest.
- Cover: `test_forgetting.py:348`, `test_syncing.py:155`.

**4. One INSERT for a variant: about -19, high.**
- `catalog/store.py:81-107` and `synced.py:310-347` differ only in three platform columns, which `variant_platform_check` (migration 0070) wants all null or all set.
- Put `insert_variant` beside `insert_text` in `store.py`, with those three as `| None`. See B1 for a further step.

**5. `lock_merchant` asserts itself: about -13, high (about 8 in my area).**
- This is the merchant twin of `lock_order`. Eleven sites do `known = ...; assert known`:
  - `synced.py:99,231`, `classifying.py:114`, `entering.py:44`, `shops/forgetting.py:87`
  - `storefront/store.py:227,244,263`, `merchants/{ship_from:55, return_settings:279, classifications:90}`
- `categories.py:45` and `shop_prices.py:140` ignore the answer.
- `set_kyb_state`'s bool (`merchants/store.py:160`) is read by none of the callers I listed, so it becomes None.
- Only `settle_merchant` (`approving.py:68`) needs "no such merchant": read it first there, and keep its read after the lock.

**6. `NewApp` is `ShopApp` without an id: about -15, high.**
- `apps.py:19-29`. Make the id in the caller: `create_app(conn, keys, app: ShopApp, now, rng) -> None`.
- `__main__.py:93-95` and `tests/shops/support.py:102-103` lose their read-back and assert. `seed.py:696` makes the id first.
- `test_shop_apps.py:52` (`client_secret == SECRET`) then proves nothing unless that test reads the app back. Every session test in `test_connecting.py` still opens the app from the database.

**7. `Maker` read directly: about -15, high.**
- `defaults.py:34-37, 74-83, 97-111`: `_MakerRow` is copied field by field into `Maker(id, MakerDetails)`. Make `Maker` flat and use it as `row_type`.
- `MakerDetails` stays as the input of `add_maker`.
- `.details` goes at `shop_html.py:277,592,736` and `staff_products.py:792`. `_maker_text` then takes a `Maker`.

**8. Row readers: about -16, high.**
- `shops/store.py:80-109` and `apps.py:105-115` open `class_row` cursors by hand; `fetch_one` does it.
- `_StateRow` (`store.py:111`) becomes `one_value(..., ConnectionState)`, as `merchants/store.py:202` does with `KybState`.

**9. `_end_code` asks twice: about -10, high.**
- `catalog/forgetting.py:258-309`. Read the SKU's codes once, newest first.
- If all are None, delete. Else, if it was in force and `codes[0]` has a code, withdraw. The assert goes.
- Cover: `test_forgetting.py:568, 640`.

**10. `dev_client._send` returns the object: about -9, high.**
- `ask_access`, `read_shop` and `read_brand` (221-226, 266-271, 292-297) each check bytes, call `object_of`, then check again. Use `is_object` once, as `_read`'s callers do.

**11. The shop's address by its connection: about -9, high.**
- The same `_ShopRow` and query are at `inbound.py:318-347` and `shops/forgetting.py:41-66`. Put one record and one function in `shops/store.py`.

**12. Needless types: about -15, high.**
- `ShopConnection` (`records.py:97`) is only the base of `LockedConnection`: make them one.
- `Written(added_variants)` (`synced.py:44`) becomes a documented bool, as `remove_product` returns.
- `COUNTRY` and `_COUNTRY` (`dev_client.py:88`, `shopify.py:126`) repeat `reading.country`: call that.

## A. Findings: tests

**T1. `_enter` in `test_forgetting.py:157-190`: about -30, high.** It has the same body as `tests/flow/forgetting_checks.py:295 enter`, a module the test already imports from. No caller uses the maker id it returns.

**T2. `_shown` and `_classify`: about -20, high.** `test_forgetting.py:206-213` and `test_syncing.py:75-103` rebuild `shown_now` and `classify` of `tests/flow/catalog_actions.py:155, 178`. `tests/storefront/support.py` already uses those.

**T3. Counting tables in `test_shop_pages.py:401-411`: about -8, high.** A `for`/`match` picks each SQL text. Loop over the literals with `count_rows`. See E, as this test also needs a fix.

**T4. The made-up maker: about -16, high.** `MAKER` in `test_shop_prices.py:81` equals `WEAVER` in `tests/flow/entering_actions.py:58`. `test_classifying.py:59` can use that too, as no test there reads its fields. `forgetting_checks.py:300` is one more copy.

**T5. `_run` and `_connect`: about -25, medium.**
- `test_syncing.py:60-73` and `test_shop_prices.py:136-148` are `run_shops` and `open_shop` of `tests/storefront/support.py:60-72`. Move those two to `tests/shops`; `open_shop` goes in `catalog.py`, as `put` is there.
- Tests that act before connecting (`test_syncing.py:228`, `test_shop_prices.py` taxes and link) need their own `install` first. Check that a second install does not change what they test.

## B. Uncertain

1. **`_insert_variant` and `_update_variant` as one upsert** (`synced.py:310-381`): about -35 beyond finding 4. It needs `ON CONFLICT (id) DO UPDATE` with `product_id = excluded.product_id`. Today a variant that moved to another product raises on the primary key until the first product is read again; the upsert would move it silently. Unknown whether a platform ever does this.
2. **`lock_product` inside `suggest_merchant_code`** (`suggestions.py:61`): about -3. Its own message says the caller holds the lock, and `UNIQUE (product_id, source, number)` backs it.
3. **`AccessRefused.detail` and `SessionRefused.detail`** are written at 12 sites and I found no reader. Either drop them (about -6) or put them in `RetryLater`'s text, which would help a person more.
4. **`sign_request`** (`dev_client.py:142`, `shopify.py:246`) differs in audience and lifetime only. Sharing it in `calling.py` saves about 8. This touches step 9: wait for Haravan's sign-in.
5. **`test_price_properties.py`** (31 lines). `test_shop_prices.py:110` still covers the rule: `HALF_AWAY_FROM_ZERO` to `HALF_EVEN` fails its case `(3, 1/5) -> 3`, since 2.5 would give 2. `tests/money/test_rounding.py:108,117` has properties of `divide`. Lost: random rates through `price_without_tax`.

## C. Patterns likely elsewhere, and shared packages

- Hand-written `class_row` cursors where `postgresql_kit.rows` has a function, also in `merchants/classifications.py:153, 171`. An ast-grep rule could refuse a `class_row` cursor followed by a lone `fetchone` or `fetchall`.
- A `share_*` or `lock_*` result dropped, then the same row read again (finding 3).
- A step builds a whole domain record because the callee asks for more than it uses (finding 2).
- `_note(answer)`, the redirect's note, also in `test_prices.py:265`, `test_classifying.py:134`, `carrier_invoices/test_deciding.py:162`, `test_carrier_invoice_import.py:69`, `flow/carrier_invoice_actions.py:249`. Suits `tests/helpers.py`.
- Nothing here is ready for a shared package.

## D. Rightly left alone

- `WITH gone AS (... ORDER BY ... FOR UPDATE) DELETE`: the row-order check (`tests/row_order/`) asks for this shape.
- The registry's one function per operation, and `RetryHeader`, `WebhookHeaders` and `AdminFrame`: the seam step 9 needs.
- Session checks in both clients: a shared helper saves nothing once its results are unpacked.
- `ON CONFLICT DO NOTHING` + `Stale` in `inbound.py`: `test_connecting.py:469` proves it is needed.
- `TaxTakenOut` and `ProductDetails` `__post_init__`: a cheap guard on money, and one on links.
- `_DecisionRow`: `text[]` arrives as a list, while `Evidence` holds a tuple and is compared whole.
- `create_product` is used only by the seed and tests, but the design keeps products made by hand (`design-storefront.md` §3, §9).
- `connection_known`: a posted form can name an unknown shop.
- `test_a_shop_that_left_sells_nothing...` (`test_forgetting.py:767`): the only direct test I found of `Need.INSTALLED`.

## E. Totals

- **Read in full:** all 14,120 lines of the area. Of the docs, only `design-storefront.md` 80-330 and `plan-storefront.md` 180-312. Callers in web, seed, merchants, storefront and tests/flow only as far as the proofs needed.
- **High-confidence sum:** src about -230, tests about -74. Medium: tests about -25.
- **Likely bugs:** none found.
- **Tests to fix, not delete:**
  - `test_a_form_we_cannot_read_writes_nothing` (`test_shop_pages.py:394`) counts only boxes, makers and defaults. For its `type-weights` and `prices` cases the "writes nothing" half cannot fail. Count `product_type_weight` and `shop_price_answer` too.
  - The docstring of `test_shopify.py:1-2` says no store has confirmed the answers yet; step 5e is done, and tests there cite a real store.
