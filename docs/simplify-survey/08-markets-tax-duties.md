# 08 Markets, tax, duties, scripts/markets.py, scripts/shop_gateway.py

Net lines are estimates unless marked "counted". "Probed" means I ran it read-only on the real `docs/markets/` files.

## A. Findings: src

1. **tax/explain.py: one exit per case. -55, high.**
   - Give `ChargeRow.own`, `problem`, `missed`, `rate` and `says` defaults (None / `()`). All 7 constructors are in this file and 16 lines only spell the empties.
   - In `_charge` (369-482), the six `return _no_rate(...)` become `problem = ...` with one return at the end. The three `Found` returns (404, 414, 433) differ only in `says` and `own`, so they become one.
   - The `SellerCollected` and `BorderPaid` cases make the same 14-line `_charge` call and differ only in `collected`.
   - `_charge`'s `line` is `Line(check.hs_code, check.origin, frozenset())`: build it inside.
2. **markets/store.py: drop `_Shipping` / `_read_shipping` (~985-1040). -25, high.** A nine-field record made once and copied field by field into `MarketSet` in `read_market`. Do the three inline reads and six calls there.
3. **markets/load.py: drop `_Changes` and `_changes`. -18, high.** `lines = describe_changes(await market_in_force(conn), market)`. `had_previous` is not needed: with no earlier load `describe_changes` always returns its one "first load" line, so an empty list already means there was one.
4. **duties/lookups.py `_MarketInForce` / `_market_in_force` (~402-412). -14, high.** An exact copy of `store.MarketInForce` / `load_in_force` (store.py:115-126).
5. **source.py uses its own helpers. -34, high** (absorbed if B1 is done).
   - `_landed_rates` and `_hs_rates` spell out `_place` and `_optional_day`: -12.
   - Categories, HS prefixes, countries and duty_sources spell out `_once`: -9.
   - `_currency` is `_choice(errors, at, column, Currency)`: -8. Only the error wording changes. This also settles the known `currency_of` site here.
   - Dead branch in `_check_references`: a landed rate's "unknown country". `Scope.country` is only set when the code is in the same country set: -3.
   - `_routes` appends `SourceError(at.file, ...)` where `_fail` exists: -2.
6. **"Latest row per key". -11, high.** In `rules._in_force` (113-141) the `order` list is redundant: a dict keeps a key's first position when its value is replaced. It and `line_rates._latest_per_key` (~270) can end in `return list(latest.values())`.
7. **changes.py `percent_text` is `f"{decimal_text(rate * 100)}%"`. -9, high.** The loops are the same. Only a percentage with 5 to 8 decimals prints differently (as a decimal, not n/d).
8. **"Country, then its groups" list. -3, high.** Built in `rules.py:100-103` and `line_rates.py:253-256`. `places_of(market, iso2) -> list[Scope]` in rules.
9. **source.py reference checks. -20, medium** (survives B1). About 14 three-line "unknown X" blocks and 7 "neither a country code nor a group" blocks. `_known(errors, file, line_no, what, name, known)` and `_place_known(errors, file, line_no, scope, places)` keep every check and its text. The script's `known_ref` is the same idea.
10. **duties/lookups.py `_comparison` (~618). -7, medium.** It re-checks four words our own CASE writes. Type `_VendorAnswerRow.comparison` as `Comparison`; other row fields also trust the SQL.

## A. Findings: scripts/markets.py

It has no tests. `.ai/rules/commands-and-tests.md:170` gives the method: compare old and new `build` output, then `check` with planted errors.

11. **Let the loader check what the loader reads. -150, high** (line count medium). Ten tables are validated in both the script and `source.py`. Have `check` call `mor.markets.source.parse(read_texts(DATA))` first and print `error_text`, then keep only research checks. `shop_gateway.py` already imports `mor`.
    - Goes entirely: `check_countries`, `check_groups`, the reference, enum and number checks of surcharges, transit, restrictions, services and rate_cards, the duplicate/empty/number checks of rates, about half of `check_landed_rates`, and most value tuples (`SURCHARGE_BASES`, `TRIGGERS`, `RULES`, `COLLECTED`...).
    - Must stay, as the loader does not check it: question and `awaiting_answer` links, `checked_on`, `carrier` in providers, supersedes, weight drops and `ack`, zones without rates, fuel row on a fuel-included card, unused landed columns that must be empty, no duty charged on duty, band overlap.
    - `EXPONENT` (22 lines) becomes `mor.money.currency.exponent`; AGENTS.md wants one table. Probed: equal.
    - `read_fx_rates`' conversion becomes `chained_rate(market.fx_rates, currency, USD)`. Probed: the same 15 rates. `to_usd_cents` is `round_half_up(exact_usd_cents(...))`.
    - Gain: `check` would also cover hs_rates, duty_sources, routes, fees, return and registration files, which it does not read today.
12. **`scroll_table(head, rows)`. -90, high.** 19 `{"class": "scroll"}` divs, nearly all wrapping `table(thead(tr), tbody)` over about 8 extra lines each. A `status_cell(row)` replaces four 4-line cells.
13. **Closed sets from `mor.markets.records`. -30, medium.** `ResearchStatus`, `CardFuel` and `Charge` replace the `Literal` plus tuple pairs, and `as_status` and `fuel_of` become the enum call.
14. **Small, -5, high.** `write_raw` repeats `bold_row`; `sheet_landed` repeats `set_widths`.

## A. Findings: tests

15. **test_markets.py `test_the_paths_point_at_the_repository`: delete. -5 with its import, high.** Covered by `test_the_research_files_parse_into_a_complete_set`. Changing `parents[3]` to `parents[2]` in load.py:33 makes `read_texts` return errors there.
16. **test_tax_paths.py `test_the_limit_itself_is_inside...`: delete. -9, high.** Covered by `test_every_sg_order_takes_exactly_the_band...`, whose `@example`s are 40000 and 40001. Changing `value <= limit` to `<` in paths.py `band_holds` must fail it. First move `assert anything_at_border(...)` into that test's else branch: it is the file's only positive assertion of it.
17. **test_tax_paths.py: `_duty_rate(..., hs_rows=TH_HS)`. -16, high.** The two "unconfirmed" tests repeat its body to change one row.

## B. Uncertain: worth a decision

1. **source.py decoded with msgspec (README, "Waiting until needed"). About -350 of the 940 lines between `# --- fields` and `# --- references`, medium.**
   - Shape: one `Struct` per file named by its columns; empty cells left out so defaults apply; one `msgspec.convert(cells, kind, strict=False, dec_hook=...)`; then a builder. The reference checks stay.
   - Probed: landed_rates (29) and hs_rates (4) through structs, and fx_rates (14), zones (3,129) and service_restrictions (54) straight into the existing dataclasses, equal today's result. registrations also matched, but the file is empty. The other 14 files are not probed. The line figure comes from a draft I did not run or keep.
   - Needs: a `dec_hook` for `Fraction` (keeps today's strict decimal pattern); a header check, as a renamed optional column would otherwise read as empty (today's `row.get` has that hole for some columns); an agreed way to list struct fields under the no-reflection rule; `test_a_rate_that_does_not_parse_names_its_column` gets new wording.
   - Changes: one error per row instead of all; integers also accept `5.0` and `1e3`, and refuse `007`; the word `null` in an optional date cell reads as empty.
2. **Content hash from `msgspec.json.encode(market, enc_hook=..., order="deterministic")`. About -150 in records.py.** It replaces `_canonical_lines` and its helpers, and would have prevented bug 1 below. Probed: encodes, and equal for two parses in one process. Costs: every stored hash changes, so the next `--write` stores one identical new load and open quotes are quoted again. The house rule "serialized field by field" is about contracts; whether it covers a hash is for the user.
3. **Two public `percent_text`** (`markets/changes.py:615`, `web/staff_layout.py:128`), same but for the non-terminating fallback. One would save about 11 more.
4. **`Loaded.previous`** is read only by a test. -3.
5. **`fee_cents`** applies the minimum in three places; once at the end would save about 6.

## C. Patterns and other areas

- Full market set read twice: `returns/requests.py:288` calls `read_market` for the load it already holds as `in_force.market`. That is about 10,500 zone and rate rows, while holding a shipment lock.
- `latest_load` then `read_market`, where `load_in_force` or `market_in_force` exists: `carriers/prices.py:461`, `seed.py:206` and `:284`.
- `quote/shipping.py:226-230` repeats `quote/levels.py` `groups_of`.
- `_fraction` (duties/lookups.py:302) equals `_optional_fraction` (store.py:767).
- Nothing here for the shared packages.

## D. Rightly left alone

- store.py `_XRow` records: each differs from its public record (Fraction pairs, Scope, Money, list to tuple). `fetch_all` there saves no lines.
- changes.py's 20 key and 20 field functions: shorter only through reflection.
- Tax validations in source.py that repeat a CHECK: they name file and line, and a dry run never reaches the database.
- `check_dates`' pattern: `parse_iso_day` alone also accepts `20261106`.
- The prod refusal test in tests/duties: the registry's only direct test.
- shop_gateway.py: nothing.

## E. Totals

- Read in full: all files of the area, about 11,800 lines, plus design-markets-data.md. design-quote.md: lines 1-175 only. README: searched and read in part.
- High confidence: src -169 (-135 if B1 replaces item 5), scripts -245, tests -30. Medium on top: src -27, scripts -30, B1 -350, B2 -150.

**Likely bugs**
1. **A changed live route is never loaded** (probed). The `route|` line in records.py `_canonical_lines` leaves out `route.service`. Changing the service of a `carrier_api` route, which has no card, keeps the hash: the dry run lists the change, `--write` says "unchanged".
2. **`scripts/markets.py check` refuses a law change entered ahead** (probed). design-quote §2 says to add a second row with a future `effective_from`; `BandKey` has no date, so it reports "rows overlap". The script's `landed_rate` also ignores `effective_from`.
3. **The loader accepts two landed rates with one key, and the report misleads** (probed). A second SG `up_to` row with limit 500 is reported as "400 -> 500", but both rows load and `_in_force` keeps the first, 400. hs_rates and surcharges have no duplicate check either, in the loader or the script. Fix: `_once` on the key `changes.py` uses.

**Test gap (none found that cannot fail)**
- `test_the_research_files_load_once_and_read_back_as_loaded` never compares registrations, hs_rates or duty_sources; the registrations file is empty, so that one needs a made-up row.

**Files written outside the repo**: before the instruction to write only this report, I made `scratchpad/mk/probe.py` and `mk/ck.py`. The repo is unchanged.
