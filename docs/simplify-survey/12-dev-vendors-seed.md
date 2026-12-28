Read-only review. Nothing was run in the repo. Savings are my estimates, net of shared code, imports and calls. `dv` = `src/mor/dev_vendors`.

## A. Findings: src

**A1. Row records copied field by field into an identical answer: about -280, high**
Read the row straight into the answer `Struct`, whose `Literal` fields replace the `str`-to-`Literal` functions. `class_row` only calls `cls(**columns)`, so a `Struct` works. A `kind::text` read into a `Literal` field is already done at `dv/carrier_invoices.py:588`. The guarantee is the column's enum type in `migrations_fake`. A stray value no longer raises, but every writer passes the same `Literal`.
- psp (-158):
  - `_EventRow`:636, `_event`:740 and `_event_kind`:757 go; read `Event`. Four copy loops go.
  - `_RefundRow`:1337, `_refund`:1347 and `_refund_status`:1359 go; read `Refund`.
  - `_AccountRow`:578 and its `match` go; read `_Account`.
  - `_status`:672 and `_dispute_status`:1765 go, once `_PaymentRow.status` and `_DisputeRow.status` have their `Literal` type.
  - `_WebhookRow`:835 goes: select `webhook_url AS url, webhook_secret AS secret, webhook_payload = 'thin' AS thin … AND webhook_url IS NOT NULL` into `_Webhook`. Two CHECKs tie the three columns together.
- carrier (-67):
  - `_EventRow`:1161 and `_event`:1169 go; read `TrackEvent`.
  - `_KeyedLabelRow`:761 becomes `LabelAnswer` and `_FoundRow`:769 becomes `FoundAnswer`, with `label AS label_pdf, commercial_invoice AS commercial_invoice_pdf`.
  - `_script`:1150 goes, with `_LabelRow.script: Script`.
- rail (-53): `_TransferRow`:291, `_EventRow`:301, `_transfer`:315 and `_event`:326 go; read `Transfer` and `Event`.
- bank (-6): `_Scripted`:313 becomes `maybe_value(…, str)`; the table's primary key is `account`, so there is at most one row.

**A2. One signed push for psp, carrier, rail and shop: about -45, high**
Sites: `psp._push`:863, `carrier._push`:1112, `rail._push`:947, `shop._push`:611; `sign` at psp:536, carrier:446, rail:273.
All four sign with HMAC-SHA256 hex, use `secret + "-wrong"` for a bad signature, send once or twice, and count anything but 200 or a `TransportError` as failed. In a new `dv/webhooks.py`:
```python
type PushHow = Literal["once", "twice", "bad_signature"]
def sign(secret: str, payload: bytes) -> str
async def push_signed(outgoing, url, secret, payload, how: PushHow,
                      signature_header: str, other_headers: Mapping[str, str]) -> bool
```
Shop handles `held` first, which narrows its own `PushHow`. Two test files import `sign`. Do not use `mor.vendor_inbox`: a fake must not sign with the code that checks it.

**A3. Faults parsed by a loop over a second list: about -44, high**
`psp._take_fault`:569, `duty`:107, `carrier`:481 and `shop`:381 end in `return msgspec.convert(taken, Fault | None)`, as `rail.py:522` nearly does. I ran that expression on a `type` alias: it accepts a member and `None`, and refuses others. The `FAULTS` tuples (psp:265, duty:47, carrier:134) then have no reader; no test imports them.

**A4. One JSON body reader: about -33, high**
47 copies of `try: decode / except DecodeError: return 400`. `mor.web.forms.read_form` is the model. In `answers.py`: `async def read_json[T](request, body_type: type[T]) -> T | None`, decoding `await request.body() or b"{}"`.

**A5. Fake HTML pages: about -30, high**
`psp.handle_hosted_page`:2354-2371 repeats `psp._fake_page`:2388, and `shop._admin_page`:504 is a third copy. One `fake_page(title, *content, status=200)`, with the icon link for all.

**A6. `fetch_one`, `fetch_all`, `one_row` for hand-made cursors: about -26, high**
- 18 `cursor(row_factory=class_row(…))` blocks: psp 9, carrier 4, shop 3, bank 2. Four are already counted in A1.
- Five `rows[0] if rows else None`: psp:699, 716, 983, 1095, 1108.

**A7. Each seed function refuses prod again: about -24, high**
`lock_seed` (seed.py:187) refuses prod as the first step of the same transaction, and `_main` is the only `src` caller. Eight functions repeat the check (:204, 282, 390, 474, 556, 678, 937, 972) and `_main` asserts eight times.

**A8. `ErrorAnswer` and `_error` are the same in duty:89, bank:117, rail:246, shop:252: about -22, high**
Move them to `answers.py`. psp (with the payment) and carrier (with a detail) keep their own.

**A9. Matches that list faults the call cannot get: about -21, high**
carrier:894-908 and :1039-1054 list six or seven impossible faults to do nothing. Two `if`s do, as in psp.

**A10. `handle_cut_settlement`: about -18, high**
- `_CutLine` (:809) defaults `fault=None, settles=True`: nine lines go.
- The loops at :2740 and :2753 become one over the two line types.

**A11. `public_ids.py:85-145`: about -18, high**
Nine parsers become `return None if found is None else OrderId(found)`.

**A12. Small ones: about -27, high**
- `UninstallBody`, `RedactBody`, `DeleteBody` (shop:140, 144, 185) become one `PushBody` (-10).
- `_DisputeIdRow` and `_BatchIdRow` (psp:2098, 3016) become one (-6).
- `rail.handle_convert`:739-753 has two `is None` blocks in a row (-3).
- `sealed._number`:64 becomes a lambda (-4).
- `migrate_fakes`:41 uses `connection.connect` (-2).
- The four locals at psp:2332 (-2).

**A13. Further `_new_id` sites (known): -20**
rail:350, carrier:741 (no underscore after its prefix, so the shared one takes the whole prefix) and shop:361; psp:2889 reads the sequence by hand.

**A14. Unknown flavour as an error: about -65, medium**
30 `if flavour is None` or `at is None` blocks (carrier, carrier_invoices, shop). `flavour_of` and `_flavour` could end in `msgspec.convert(…, Flavour)`. Without the guard a wrong address gives a 500, `Invalid enum value`, instead of a 404. Only our seed, tests and a developer write these addresses, and no test asserts `unknown_flavour`.

**A15. Seed calls as data: about -45, medium**
Six functions (seed.py:324, 510, 585, 608, 642, 721) repeat `try/post/except/status`. Let each return `list[FakeCall(url, body)]`, and one `tell_fakes(http, calls) -> FakeUnreachable | None` send them. The six-step `if unreachable is None` chain in `_main` goes. Eight test calls change.

**A16. Faults on psp reads: about -22, medium**
11 GET handlers repeat take, 500, then hang after the read. A read does no work, so one helper can hang first: `_failed_read(conn, account, operation, hang) -> Response | None`. A timeout then comes before a 404 or 409, and that read's statement is not run.

## A. Findings: tests

**T1. With A7: about -45, high**
Delete `test_the_psp_seed_is_refused_in_prod` (test_seed.py:255), the prod half of :129-143 and the `SeedInProd` asserts. Survivor: `test_the_seed_is_refused_in_prod` (:50). It fails if the `if` in `lock_seed` goes. Delete only together with A7.

**T2. `test_carrier_fake.py:137-156`: about -12, high**
It rebuilds what `_occurred` (:194) returns. Compare `list((await _occurred(http, n)).items())`.

**T3. `_book` in test_carrier_invoices_fake.py:46: about -15, medium**
Same body as `_book_body` in test_carrier_fake.py:78 but for service, incoterm and value. Goes with the known `_party`.

## B. Worth a decision

1. **One frozen record for a fake's outside: about -380.** `Side(database_url, open_connection, outgoing, clock, hang)` passed to each handler instead of up to five arguments. 85 functions spend 330 lines on wrapped signatures, and the route closures and `app.py` shrink too. Against it: a signature no longer shows which handler uses the clock or can hang, and `mor/web/main.py` passes them one by one. Your call on "a function takes what it needs as arguments".
2. **Let a bad body raise**, instead of A4: about -140. The fakes' callers are ours, but a real vendor answers 400.
3. **`_VariantRow` (shop:1341), `_BillLineRow` and `_BillChargeRow` (carrier_invoices:597, 607)** go if children are read per parent: about -45. It adds statements.

**Trap for B3 and A16:** the parallel fuzzers schedule per statement. A changed count in a fake shifts what the pinned seeds 176226 (`test_shipment_runs.py:1234`) and 7844 (`test_return_runs.py:911`) mean. The other items keep the count.

## C. What the five fakes can truly share

| Part | Share? | Net |
|---|---|---|
| Signed push, `sign`, `PushHow` | yes (A2) | -45 |
| JSON body reader | yes (A4) | -33 |
| `ErrorAnswer` | four of six (A8) | -22 |
| Next id | yes (A13) | -20 |
| HTML page | psp, shop (A5) | -30 |
| Fault queue | no: psp queues by account and operation, carrier and shop by operation, duty in one queue; rail and bank have one slot. Tables differ and SQL must be literal | 0 |
| Idempotency keys | no: a unique key on the row, a key table, or the account's lock | 0 |
| Release, redeliver | no: each reads its own events; psp and carrier resend failed ones, rail all, shop also held ones | 0 |
| Paging | no: by sequence, id, file name or line, as each vendor would | 0 |

- `carrier_invoices.py` sends no webhook and has no fault queue; it already shares with `carrier.py`.
- `Settings(` is built by hand nine times in `test_seed.py`, and in `tests/web` and `tests/api`: one factory.
- Shared packages: nothing. A search for signing and fault names found no such fakes in another project.

## D. Rightly left alone

- `ZERO_DECIMAL` in bank and rail differ on IDR on purpose.
- `CUT_FAULTS`, `BANK_FAULTS`, `INVOICE_FAULTS` and shop's `FLAVOURS` are read by fuzzers, tests or the sandbox page.
- Every route and scripted fault I searched for has a caller outside the fakes.
- `_keyed_label` read twice in `handle_book`: the second read answers two calls with one key at once.
- `ids`, `dates`, `config`, `audit`, `entity`, `provider_accounts`, `vendor_failures`, `vendor_inbox`: nothing.

## E. Totals

- Read in full: 13,044 lines, all of the area. Also `test_seed.py` and parts of the callers. `migrations_fake`: the baseline's types and tables, not every later file.
- High confidence: src about -610 (A1-A13), tests about -57.
- Medium: src about -130, tests about -15. B is not counted.
- Likely bugs: none. Doc drift: `design-architecture.md` §6 says a postcode `LOST` picks the scenario; the first address line does (carrier.py:451).
- Tests that cannot fail: none found.
