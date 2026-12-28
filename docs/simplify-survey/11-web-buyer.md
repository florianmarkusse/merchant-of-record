# Survey: buyer, order and storefront pages, main, sandbox, browser tests, ts, css

Read-only. No tests were run. "Counted" savings come from an AST script over the current files at 88 columns; the rest are estimates.

## A. Findings, src

1. **`db/connect.py:15`: make `open_connection` positional (about -200, high, counted).**
   - Drop the `*`. `async with await connect(settings.database_url, open_connection) as conn:` then fits on one line. Today it takes three, and four with `transaction(conn)` beside it.
   - `str` and `Connect` cannot be swapped unnoticed, so the keyword protects nothing.
   - Script total: 216 lines, about 200 in `src/mor/web` and 15 in tests. Most in `api.py` 30, `staff_payout.py` 21, `storefront.py` 16, `order_pages.py` 12, `webhooks.py` 12.
   - Mechanical, and across other readers' files: one commit of its own.
2. **`main.py:727-1189`: `_get(path, endpoint)` and `_post(path, endpoint)` returning a `Route` (about -190, high, counted).**
   - 63 of the 161 routes span several lines, only because of `methods=[...]`. With the two functions 13 still do. Saves 200, less 8 for the functions.
   - Both stay in `main.py`, so the shared `routes-in-route-table` rule still holds.
   - `tests/web/test_accessibility.py:177-190` reads the AST for `Route(... methods=["GET"])`. It must look for `_get` calls instead, and gets 3 lines shorter.
3. **One frame for the buyer's pages (about -65, high that it saves, medium on the number).** A new `buyer_layout.py` beside `staff_layout.py` and `shop_layout.py`:
   - `buyer_head(page_title, *extra)` moves from `order_html.py:398`, with the stylesheet passed in `extra`. It replaces the same charset, viewport, robots, icon and title tags at `buyer_html.py:195-218`, `invoice_html.py:227-243`, `storefront_html.py:120-144`.
   - `buyer_page(page_title, merchant_name, *content, head_extra, body_attrs)` holds the html, header, main and footer that `buyer_html.py:193-232`, `order_html.py:477-487` and `503-557`, `order_return_form.py:274-344` each write out. `buyer_footer` moves with it.
   - `waiting_head()`: the noscript refresh and `waiting.js`, with one `REFRESH_SECONDS` (`buyer_html.py:84, 183-186`, `order_html.py:67, 495-498`).
   - `cart_section(lines)`: `buyer_html.py:235` and `order_html.py:499-501, 523` are the same markup.
   - `transit_text(option)`: `_days` at `buyer_html.py:345` and `order_html.py:102` differ in a leading comma.
   - `address_block(lines)`: `invoice_html.py:74` as it is; `order_html.py:111` passes its list.
   - Keep `<meta name="referrer" content="same-origin">` as `extra` where it is now (checkout, storefront). The order pages set it by header.
4. **`sandbox.py:353-446, 617-661`: `_button(action, label, fields, *inside: Child)` (-22, high).** The settlement, top-up and carrier-invoice forms are written out by hand only because they have a select or an input between the hidden field and the button. The markup stays the same.
5. **`sandbox.py`: one `_fake_address(database_url, open_connection, account_id) -> str | None` (-20, high).** It replaces the four lookups at 735-741, 766-772, 945-952, 969-976 and `_fake_rail` (807). One literal query: `UNION ALL` over the PSP, rail, bank and carrier account tables, each with `id = %(account)s AND kind = 'fake'`. The ids are uuid7, so one account matches at most.
6. **`sandbox.py:161-188, 449-526`: `_transfer_section` and `_refund_section` (-27, medium).**
   - `RefundRow` and `TransferRow` differ in the name of the vendor's id and in the state's type. One `SentRow(account_id, account_name, theirs, state, amount_minor, currency)`, both queries aliasing to it.
   - `_sent_list(rows, action, id_field, paid, sent_back) -> Html` builds the `<ul>`; the two sections keep their own heading and words.
   - `paid` and `sent_back` are the outcomes each fake takes: `paid`/`returned` for the rail, `succeeded`/`failed` for the PSP. Form field names stay, so the tests that post them do too.
7. **`buyer_html.py:485-511` `_paying` (-10, high).** The first and third branches give the same markup. Ask `NEEDS_PERSON` first, then `attempt is None or attempt.state != ACTION_REQUIRED or attempt.action is None` gives "Confirming your payment…" once. Its second argument is always `view.attempt`: drop it.
8. **`buyer_html.py:564-572` `_shows_card_fields` (-11, medium).** `BuyerView` is built only at `buyer.py:178`. Put the two states it asks for (session `PAYING`, attempt `ACTION_REQUIRED`) into the condition at `buyer.py:173-174`, which already asks for the action and its secret. The page then only asks `view.card_fields is not None`.
9. **`buyer.py:119-128` and `storefront.py:182-187`: countries by name (-7, high).** One `countries_named(market, codes) -> tuple[Country, ...]` in `checkout/countries.py`. The `status == OPEN` test at `buyer.py:125` is a repeat: `country_rules` returns `NotOpen` otherwise (`markets/rules.py:72`), so such a country is never in `countries`.
10. **`order_return_form.py` (-9, high).** 394-401: build `_first_shown` only when `sent is None`, else `replace(sent, number=number)`. 434-436 and 515-517 are `order_pages._to_order` (178): make it public.
11. **`buyer.py:274-278` (-4, high).** `read_form(request, dict[str, str])`, as `order_return_form.py:467` does. Same 400 on bad bytes. Lines 313 and 335 can use `_page_url` (343).
12. **`sandbox.py:97-144, 731-734, 967` (-3, high).** Type the fields `CutFault | Literal[""]`, `BankFault | Literal[""]`, `InvoiceFault | Literal[""]`: decoding refuses the rest with the same 400. Tried on this msgspec: it works. `test_sandbox.py:95` still covers the settlement form.
13. **css (-3, high).** `buyer.css:113-114` are one rule with two selectors. `buyer.css:125` `button:disabled`: no buyer page or script disables a button.

## A. Findings, tests

1. **`page_states.py:200` `_open`: `url: str | None = None`, meaning the route itself (about -40, high).** 35 calls name the route twice (counted), 10 of them over seven lines. The field `said` (190) is read by nothing: `_state` checks its own argument (-2).
2. **`page_states.py`: an order of its own (-25, high).** `_paid_order(setup, address=SG_ADDRESS)` for the new session, address, drain, `option="live:exp"`, approval and drain at 861-866, 913-918, 1304-1310, 1381-1396 (`_return_pages` sets the return settings before calling it). `_order_url(setup)` for the read and assert at 295-298, 438-440, 806-809, 919-922, 1311-1313, 1397-1400.
3. **Fold `test_return_pages.py:375-392` into `test_cancel_pages.py:247-262` (-17, high).** Both label, scan, cancel, drain and read the same page. Move the two asserts of its own ("You can still withdraw from the contract, below.", "Withdraw from contract here"). The surviving test fails if `order_html.py:237` loses that sentence.
4. **Fold `test_cancel_pages.py:265-280` into `test_return_pages.py:348-372` (-15, high).** Both cancel after a known scan and expect 409. Move three asserts: no `/cancel` link on the page before, "It is too late", no `shipment_cancellation` row. The surviving test fails if `order_pages.py:238` changes its words, or if the refused cancel is stored.
5. **`_order_url` three times (-10, high).** `test_cancel_pages.py:198`, `test_return_pages.py:69`, `test_refund_pages.py:67`: one in `tests/payments/support.py`, which item 2 can use too.

No test goes without its asserts moving.

## B. Uncertain

- **The wrappers in `main.py:97-725` are 667 lines** (counted, blank lines included). About 120 of them differ only in which handler they call, over six argument lists. Three adapters (`_read`, `_read_now`, `_write`), each taking a handler and returning an endpoint, plus `settings` instead of `url` everywhere, would remove roughly 400. But the house rules refuse `partial`-style indirection. It is the largest block in the area, so worth asking the user once; I would keep it unless they want the exception.
- **The cross-site check: 53 sites of two lines in `src/mor/web`.** A `require_same_origin(request)` that raises Starlette's `HTTPException(403)` saves about 50, against the errors-as-values rule. A guard around the app would also cover a new form nobody remembered to guard, but needs a list of paths that take no form (`/webhooks`, `/v1`, `/shops`, the fakes). A security decision.

## C. Patterns, shared packages

- `staff_layout.py:80-98` and `shop_layout.py:64-85` write nearly the same head; robots and icon differ.
- `SAME_SITE` is defined in about 20 test files; sharing it saves few lines, as each then imports it.
- `events/release` posts, the known shared helper: `test_cancel_pages.py:45`, `test_return_pages.py:379`, `page_states.py:420, 693, 936, 1320, 1402`, `test_checkout_smoke.py:172`.
- `forms.py` is generic, but a search of `~/Desktop/*/src` found its names only in this project's checkouts: no reason to move it yet.

## D. Rightly left alone

- `brand_css.py` and `test_accessibility.py` both compute contrast: the test must not trust the code it checks.
- `FakesInProd` (`main.py:63, 1128`): cheap, and it guards prod.
- `csp.py`, `hosts.py`, `qr.py`, `invoice_pdf.py`, `serve.py`, `ts/`: nothing to remove.
- Colors and scales repeated per stylesheet, unused steps included: decided in AGENTS.md. Every class selector has a user, but for `staff.css:259` `td.source`, where a search of the staff pages found none; the staff reader should confirm.

## E. Totals

- **Read:** every `src/mor/web` module named in the task, `forms.py`, `staff_layout.py`, `status_wire.py`, the eight test files, `tests_browser`, `ts`, `static/css`, html-builder, `web.md`: about 11,500 lines, in full. `shop_layout.py` and the design documents only in part.
- **High confidence, src:** about -530: items 1 (200), 2 (190), 3 (65), 4, 5, 7, 9-13. **Medium:** -38 (6, 8).
- **High confidence, tests:** about -125 (15 of it from src item 1).
- **Likely bug, small:** "1 days" at `buyer_html.py:350` and `order_html.py:107` when low and high are both 1. Not checked whether today's market data has such a service.
- **Gap:** `test_the_staff_pages_load_under_the_policy` (`test_checkout_smoke.py:240`) says "each staff page" but leaves out merchants, classifications, products, returns, refunds, disputes and payouts.
- **Tests that cannot fail:** none found.
