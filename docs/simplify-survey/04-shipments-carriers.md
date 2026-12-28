# Shipments and carriers: simplification survey

I read the code and ran nothing. Net figures are my estimates, after imports and call sites.

## A. Findings

### src (high confidence unless marked)

1. **One HTTP send for the vendor clients: about -40 repo-wide, -23 of it in carriers.**
   - `carriers/dev_client.py` repeats timeout + ConnectError→`Unavailable` + TimeoutError/TransportError→`OutcomeUnknown` five times: 126-145, 264-276, 306-316, 345-355, 424-435.
   - It is also written out in `duties/dev_client.py:79` and `bank/dev_client.py:56`.
   - It already exists as a function twice, with the same behaviour: `rails/dev_client.py` `_send` and `shops/calling.py:15` `answer_to` (4 call sites).
   - Move one to a neutral module, beside `mor/vendor_failures.py`: `async def answer_to(http, timeout: timedelta, request: httpx2.Request) -> httpx2.Response | Unavailable | OutcomeUnknown`. Callers build the request with `http.build_request(...)`, as those two do.
   - `fetch_events` keeps its "any non-200 is OutcomeUnknown" line; the 5xx text is the same.
   - `psp/dev_client.py` `_send` does not map 5xx, so leave it unless its area agrees.

2. **`_account` has three copies, not two: about -24.**
   - Copies: `cancelling.py:83`, `flow.py:493` and `polling.py:156`, plus the same three lines inline at `rule_run.py:100-102`.
   - Replace with one `booked_account(conn, shipment: Shipment) -> CarrierAccount` in `shipments/store.py`.
   - `read_carrier_account` must stay nullable: `web/webhooks.py:98` and `web/staff_carrier_invoices.py:379` get their id from a request.

3. **`new_request` numbers itself: about -21.**
   - `store.py:756`. Three callers do `latest_request` + `1 if last is None else last.number + 1`: `cancellations.py:137-138`, `flow.py:402-403`, `flow.py:925-926`. The other two pass 1 for a shipment just inserted: `flow.py:293`, `returns/flow.py:182`.
   - All five ignore the returned `CarrierRequest`.
   - New signature: `new_request(conn, shipment_id, operation, target, now, rng) -> None`.
   - The shipment's lock and UNIQUE (shipment_id, operation, number) still guard it.

4. **`CustomsLine` is `CustomsItem` under another name: about -20.**
   - `store.py:160` and `port.py:114` have the same five fields, copied one by one in `flow.py:541-551`.
   - Use `CustomsItem` everywhere (`store.py` already imports from the port); the loop becomes `items=tuple(await customs_lines(...))`.

5. **Label decoding: about -17.**
   - Give `_FoundAnswer.state` (`dev_client.py:186`) the type `LabelState`; its values are the same, so the match at 333-337 goes.
   - `_label` (240) takes `answer: _LabelAnswer | _FoundAnswer` instead of four fields spelled out at both calls (295-300, 325-330).

6. **`_party_from_ship_from` / `_party_from_address`: about -13.** `flow.py:465-490` differ only in the parameter. Replace with one `_party(who: ShipFrom | Address)`.

7. **Single-column records: about -14.**
   - `inbound.py` `_Labelled` + cursor → `maybe_value(..., uuid.UUID)`. UNIQUE on the number was not checked: `maybe_value` raises on two rows, where `fetchone` took the first. **Check that constraint first.**
   - `store.py:555` `_ClosesAt` → `maybe_value(..., datetime)`. A missing return would then read as None, but `shipment.return_id` rules that out.

8. **Let msgspec refuse unknown enums: about -11.**
   - `_Part.kind: PricePartKind` and `_Answer.currency: Currency` remove `_kind` (108) and the checks at 160-162 and 165-167.
   - The result is still `UndecodableBody`; only the detail text changes, and no test matches it.
   - `_currency` stays for the invoice CSV (544).

9. **`one_row` for reads that must find a row: about -9.**
   - `_lock_lookup` (`prices.py:318-332`): `one_row` raises the same `LookupError`.
   - `read_ship_from` (`merchants/ship_from.py:116`): both callers (`flow.py:383`, `504`) assert not None.

10. **`_standing_delivery` can use `_latest`: about -5.** `tracking.py:195-207` and `232-240` run the same loop. `_latest` returns `_Place | None`, and `derive` reads `.counted_at`.

11. **`CancelLabel` (`cancelling.py:165`) is `CancelCall` (`flow.py:435`): about -5.** Same three fields. `flow` does not import `cancelling`, so there is no cycle.

12. **Fields nobody reads: about -4, and -3 in tests.** `StoredPrice.carrier_valid_until` (`records.py:137`) is only constructed; `usable_until` takes it from the row. `LivePriceRow.lookup_id` (`prices.py:527`).

13. **Medium: `live_prices` (`prices.py:538`), about -8 and up to 50-odd fewer queries, by its limit.** It builds a `FinishedLookup` per row through `_finished`, which also reads the price parts. It then keeps only total, own and `usable_until`. Build those from the row, sharing a small `_own(row)`.

### tests

1. **Release helper: about -70. Yes, one typed helper is shorter.**
   - `release_events(setup, carrier, tracking_number: str | None, *, whole=False, push="once", step: int | None = None, dated_ahead=False) -> None` in `tests/shipments/support.py`, about 20 lines. These are all the fields of the fake's `ReleaseBody` (`dev_vendors/carrier.py:392`).
   - Replaces `_release` at `test_tracking.py:35`, `test_polling.py:158`, `test_corrections.py:66` (which also drains) and `web/test_tracking_pages.py:70`.
   - Also `_scan` at `test_cancelling.py:199` and `web/test_cancel_pages.py:45`.
   - Also inline posts at `test_carrier_inbox.py:170,206,244,314,364`, `test_cancelling.py:361`, `refunds/test_undelivered.py:57`, `returns/support.py:81`, `returns/test_returns.py:288,756`, `web/test_return_pages.py:380`, `carrier_invoices/test_deciding.py:729`. I did not open the last four.
   - `test_carrier_inbox._release` stays, as it returns how each push went. `release` is taken in `payments/support.py`.

2. **Labels at the carrier: about -40.** `test_booking.py:78-95` and `test_cancelling.py:115-134` are the same record and query. `test_carrier_inbox.py:233-240`, `356-363` and `527-534` are one block three times. Put one `labels_at_the_carrier(setup, shipment)` in support.

3. **`test_booking._carrier_account` (56-70): about -20.** Use `make_carrier(setup, CarrierTrackingMode.POLL, guard)`. The only differences are a webhook secret and `BY_HAND` cancelling on `NONE`, which no booking test reaches.

4. **`test_rule_run.py:279-294`: about -20 with imports.** This is `correct_as_shown` (`tests/flow/correction_actions.py`), which `test_corrections.py` already uses. It opens its own transaction, so pass a plain connection.

5. **`test_booking.py:380-402`: about -18.** The hand-written drain is `drain_all_but(setup, ConsumerName.CARRIER_BOOK)` plus picking the one candidate.

6. **Delete `test_a_label_booked_met_again_starts_no_second_poll` (`test_polling.py:280`): about -14.** Covered by `test_polling.py:294`. Removing the `polling_state != NOT_POLLED → Stale()` check (`polling.py:169`) makes that one's outcomes `[Applied, Applied]`, so it fails.

7. **`_count(setup, table)` (`test_rule_run.py:137`): about -9.** It matches on a string; use two SQL constants with `count_rows`.

8. **Medium: delete `test_a_price_in_another_currency_is_stored_as_the_carrier_gave_it` (`test_shipping_price_lookups.py:313`): about -14.** `test_our_cards_price…` (207) already stores an SGD answer where the fake's default is VND. Storing `"VND"` in `_store_price` (`prices.py:491`) fails its total assertion.

## B. Uncertain

- **The "event as last read" join** (`max(correction_number)` over `shipment_event_reading`) is written three times: `store.py:449-456`, `store.py:957-964`, `history.py:36-43`. A database view would save about 12 lines but needs a migration. The fourth copy, `tests/flow/tracking_checks.py:103`, should stay independent.
- **`test_an_answer_we_cannot_read_goes_to_a_person` (`test_cancelling.py:458`)** nearly repeats line 284 (-20). But only it meets the fake's 405, so only it would catch a non-200 cancel answer read as `Cancelled`. A buyer is refunded on that answer, so I would keep it.

## C. Patterns likely elsewhere

- **`read_address` (`checkout/sessions.py:380`)**: 16 of its 17 callers assert not None straight after. The other (`web/buyer.py:163`) tests it for an id that I expect a foreign key guarantees. `one_row` would save about 17 lines.
- **Currency from its code** is looped in `quote/build.py:773` and `carriers/dev_client.py:115` (identical), and in `web/api_wire.py:311`, `markets/source.py:249` and `rails/dev_client.py:74` with their own errors. One `currency_of(code)` in `mor.money.currency` would serve all five.
- **Cursor blocks to `fetch_one`/`fetch_all`** save no lines on their own. Only the single-column records and the `None` asserts do.
- **Shared packages:** `answer_to` needs `Unavailable`/`OutcomeUnknown`, which are this project's. A name search under `~/Desktop` found the pattern only in this project's checkouts, so keep it in `mor`.

## D. Rightly left alone

- `registry.py`, the prepare/call/complete wrappers (`run_steps`'s contract), `_milestone_fact`, and the exhaustive matches.
- `cannot_book`: used twice, and it holds the order of the two reasons.
- `book_again`'s second account check: it covers returns.
- `Shipment.updated_at`: I found no reader, but whole-shipment comparisons (`test_corrections.py:252`, `test_rule_run.py:388`) use it to catch needless writes.
- The invoice decoder's refusals, `carrier_price`, and the PDF and empty-number checks: vendor input.
- The any-bytes decoder property tests.

## E. Totals

- **Read:** all of the area's roughly 12,000 lines.
- **Not read in full:** `docs/design-shipments.md` (opening sections and headings only). Callers outside the area only at the lines cited.
- **High confidence:** src about -183 (roughly -165 inside the area; the rest is item 1 in other domains). Tests about -190. Medium adds about -8 and -14.
- **Likely bugs:** none found.
- **Test to fix:** `test_booking.py:153-154` says "Redelivering order_paid makes no second shipment", but nothing is redelivered, so it does not test that. It also passes `SELECT 1` to `count_rows`, which expects a count. Run `SHIPMENT_CREATE` again and use `SELECT count(*)`.
