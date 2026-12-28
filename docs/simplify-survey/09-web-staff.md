# 09 web-staff

"Measured" = the rewrite was applied in memory to all `src/mor/web/staff_*.py`, unused imports removed, formatted with the project's ruff, lines counted. The shared function itself is then subtracted by hand. Nothing was type-checked or tested. Paths are in `src/mor/web/` unless said.

## A. Findings: src

**1. One `grid` for every staff table. ~225, high; +50, medium.** Put in `staff_layout.py`, as `shop_html.py:211` has it (shop_html already imports from staff_layout, so it uses the same one):
`def grid(headings: tuple[str, ...], rows: list[Child]) -> Html`
- Copies to delete: disputes:149, payout:233, products:204, refunds:100, shipment:493, and `_table` in payouts:147. merchants:163-171 builds it inline too. ~74.
- Written out in full, plain headings (17 sites, 153 measured): bank:142,322; carrier_cases:401; carrier_invoices:243; classifications:180; returns:162,257; sessions_html:65,130,193; settlement:128,235,299,332; shipments:258,336,382. Outside the area: abroad_html:115 (8).
- Medium: 5 tables whose number headings are right-aligned (`th.num`): carrier_cases:161,583; carrier_invoice:309; carrier_invoices:164,204. The other tables leave headings over numbers left-aligned, so today the pages disagree. Choose one look, or let a heading be `str | Html` and pass `th({"class": "num"}, …)`.
- Leave the tables in data_html and quote_html: ids, no `thead`, own classes.

**2. Let the route parse uuids. ~75, high.** Starlette has a `uuid` convertor (`{account_id:uuid}`), used nowhere here. It hands the handler a `uuid.UUID` and answers 404 for anything else. These go:
- bank:367 `_account_id`, :374 `_entry_id` (20 with their checks)
- settlement:392, and the try blocks at :430, :471 (21)
- carrier_cases:495 (11)
- carrier_invoice:350 `_invoice_id`, `_LineAddress` and `_line_address` :357-371 (29)

A handler then says `BankAccountId(request.path_params["account_id"])`. Only the 404's text changes; no test reads it. `tests/carrier_invoices/test_deciding.py:711` (`/none` gives 404) still covers it. The route names in `tests/web/page_states.py` (337, 363, 577, 600, 1644) must change with the route table.

**3. One `back_to(address, note)`. ~55, high.** Exists in `staff_carrier_forms.py:31`; move it to `staff_layout.py`. Replaces `_back` in bank:403, classifications:94, disputes:842, payout:703, payout_settings:202, products:479, shipment:243, shipments:95, and the inline redirects at merchants:476, products:259, refunds:456, returns:505, settlement:457,496. Also `sandbox.py:147`. staff_markets:456,516 add to an existing query and stay.

**4. `posted_form`: the origin check and the form in one. ~41 here, +18 elsewhere, high.** In `forms.py`:
`async def posted_form[T](request: Request, form_type: type[T]) -> T | Response`
It returns the 403, the 400 "bad form", or the record. The caller writes `if isinstance(sent, Response): return sent`. 23 handlers here (53 measured), 9 in buyer, sandbox and storefront. A new form handler then cannot forget the origin check.
- `read_form` and `same_origin` stay for handlers that answer a bad form otherwise (merchants:438, payout_settings:233) or have no form (payout refuse and look-for-money, shipments book and poll).
- One change: a cross-site POST to a malformed id gives 404, not 403.
- Keep each handler's cross-site test.

**5. `hidden(name, value)`. ~40 here, ~40 more in other web files, high.** 29 sites here, 18 elsewhere. Deletes merchants:198 `_hidden` and `_hidden_number` (disputes:380, payout_settings:85). Largest gains: products (18), quote_html (12), sandbox (18). Fits html-builder, see C.

**6. A script 12 calls load for nothing. ~27, high.** `table_filter.js` acts only on `[data-filters]` blocks, which only `staff_data_html._filters` makes. Yet bank (2), classifications, disputes, payouts (2), refunds, returns, sessions, settlement (2) and shipments load it. Drop it there and make the parameter keyword-only with a default: `staff_page(heading, current, *content, scripts=())`. That also removes the `()` line of the other calls; only the quote page and the two data_html pages pass scripts. Measured.

**7. `amount_text(amount_minor, currency)` in `staff_layout.py`. ~25, high.** Four identical `_money` (bank:112, payout:135, payouts:135, settlement:93), and `money_text(Money(a, c))` at about 26 more sites.

**8. Two `percent_text`. 12, high.** `staff_layout.py:128` and `mor/markets/changes.py:615` give the same text for every rate that ends within 4 decimals. For others the first shows a bare fraction of one with no "%", the second a fraction of a percent. Keep the second. Callers: payout_settings:111 (whole bps), products:360, shop_html:290.

**9. Smaller, high, ~25 together.**
- `_fact` five times: disputes:345, payout:243, products:622, refunds:175, returns:202. One in `staff_layout.py` (12).
- settlement: `ResolveForm`:89 and `NoteForm`:461 are the same record; the two note forms at :190 and :273 differ in address and button text (13).

**10. Payout page: four posts into two. ~45 after 3 and 4, medium.** The transfer pair (payout:815, 840) and the conversion pair (901, 928) differ only in the call and the note. Give each form a `step: Literal["look_again", "give_up"]`, one handler with a `match`, as `staff_returns.DecisionForm` and `staff_shipment.CancelForm` do. This also drops two routes and two wrappers in main.py. No callback. About 12 calls in tests/payouts change address. A union of all four in one handler would not read better.

**11. Labelled field. ~42, medium.** `label(.field, span(.label, words), control)` at 22 sites (52 measured): `field(words, control, width: Literal["", "wide", "full"] = "")`. carrier_cases gains most (23). `shop_html.field` has other markup (no `label` class), so it stays apart.

**12. One-button forms. ~28, medium.** `post_button(action, text, *hidden)` for 15 sites, 8 in payout (38 measured). Overlaps 10.

**13. Words for a value. ~15, medium.** `value.replace("_", " ")` has six named copies: carrier_forms:35,39; disputes:137; refunds:86; shipment:469,734; and inline at refunds:266,329, returns:104,106,152,225, shipment:599,945. One `plain_words(text: str)`.

## A. Findings: tests (~27, high)

No deletion of a test. Helpers only:
- `test_dispute_pages.py:209` `_dispute_first` does what `_dispute_it` (:59) does by default. 8.
- `test_staff_markets.py:294` `_words` is `words` of `tests/payments/support.py:367`; so is `tests/checkout/test_quote_flow.py:200`. 6 here.
- `test_tracking_pages.py:58-64` makes an API key by hand; `merchant_auth` does it (key dated NOW, not the clock). 6.
- `test_staff_markets.py:141` repeats `CHECK`, and :268 repeats `LIVE_QUOTE`. 5.
- `test_dispute_pages.py:183` `.replace("Decision Of loss…")` removes nothing: without a decision that table is not drawn. 2.

## B. Uncertain

- **`async with writing(database_url, open_connection) as conn:`** for `await connect(…)` plus `transaction(conn)`. 34 sites here (103 measured), 24 more in web (73): the largest saving after `grid`. `transaction-only-in-callers` allows it under `src/mor/web/`. But the candidate rule `reads-inside-transaction` recognises a transaction by a call named `transaction` with the connection as first argument, and would no longer see these. Decide with that rule. products:583 needs `tx` and stays.
- **A record for `database_url, open_connection, now, rng`.** 30 POST handlers have all four; one-line signatures would save about 183 lines, plus some in main.py. It goes against "a function takes what it needs as arguments". The user's call.
- **payout:795 `_transfer_named`, :889 `_conversion_named`** read the whole history to find one id, which `instruction_of` / `conversion_of` then look up again under the lock and raise on. If those returned None, both helpers go (24), but other callers want the raise. Not all callers checked.

## C. Notes

- **html-builder:** `hidden(name, value)`. Hidden inputs written out: recruitment 15, fruggals 7, here 47; recruitment has its own `_hidden` (`pages/outcome_pages.py:131`). `grid` depends on our CSS classes; fruggals' `data_table` (`src/pages/article.py:97`) has other markup, so it stays here.
- **Shared package:** recruitment has `same_origin` too (`routes/support.py:45`), but accepts a missing Origin where ours refuses. One shared, strict function would be a behaviour change there.
- The uuid convertor, `posted_form` and `writing` apply to other web files; main.py's wrappers are another agent's.

## D. Rightly left alone

- `_need_text` and `_state_text`, staff and shop: different words for different readers.
- The status line `p({"role": "status"}, …) if note else None`, 17 times: one line each, a helper saves nothing.
- `parse_…_id` plus 404: a convertor of our own needs a subclass.
- `_…_note` and `_not_…` matches: one case per state, by rule.
- Paging: none here, only fixed limits.
- `back.startswith(PAGE)`, the digit limits and `shown`/`seen` guards: cheap, on outside input.

## E. Totals

- Read in full: all 25 files of the area, 13,135 lines. Not read: the design documents, html-builder beyond its signatures, main.py beyond the staff parts.
- High confidence: src ~525 here, perhaps 500 after overlaps, plus ~65 in other web files. Tests ~27. Medium: src ~180.

**Likely bugs (read, not run)**
- staff_markets:218, :488 test with `isdigit()` before `int()`. `"²".isdigit()` is true and `int("²")` raises: a 500 instead of the message. `isdecimal()` fixes it. :168 and :434 let "²" through as an HS code.
- shipments:115, :139 (book, poll): a well-formed id of no shipment reaches `lock_shipment`, whose `one_row` raises: 500, where the sibling handlers give 404.

**Tests that cannot fail:** none found.

One slip: the clone script's output was first saved as `clones09.txt` in the scratchpad, then deleted. Nothing in the repo was touched.
