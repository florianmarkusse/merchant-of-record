# ShipX contract, account form & PDDP questions

Tracking commercial/legal questions from:
- `SHIPX VN_Standard delivery contract_2026568_BorderTabby (17.12.2026).docx` (Contract No. `568/2026`, Client No. `2026568`, 11 pp.)
- `ShipX-Customer account creation form.xlsx`
- `Singpost (QSM)_EU_PDDP_Surcharges_16_Countries.xlsx`

Also ties into open items in `meeting-2026-12-02.md`. All items below are
`open` (to be addressed separately from the initial API/sandbox setup).

---

### CON-1. Contracting entity & payment currency (SG LINK VN vs Amilo SG vs ShipX)
- **Status:** open
- **Evidence:**
  - Contract p. 1 names **SG LINK IMPORT EXPORT JOINT STOCK COMPANY** (Vietnam, tax code `0316141060`, Techcombank VND account) as Party B, and **BorderTabby (Amsterdam, NL)** as Party A.
  - `ShipX-Customer account creation form.xlsx` is headed **Amilo International Pte Ltd** (150 Changi Road, Singapore, `www.shipx.asia`, hotline `+65 89348965`) and asks for `Amilo ID` and portal email.
- **Questions:**
  1. What is the legal relationship between SG LINK (VN), Amilo International Pte Ltd (SG), and ShipX?
  2. Can a Dutch (or Singapore) company without a Vietnamese bank account pay **VND** to Techcombank (Art. 5.1), or can we contract/settle in USD or SGD (e.g. with Amilo SG)?
  3. Confirm which BorderTabby entity should be Party A once our NL vs SG entity decision is final.

### CON-2. Missing rate card appendix & unresolved rate-card errors
- **Status:** open
- **Evidence:** Contract Art. 3.1 states *"Freight charges are calculated according to the rate cards accepted by Party A (Appendix attached to this contract)"*, but no appendix is attached. The rate-card errors and volume tiers in `meeting-2026-12-02.md` (§7 and "By email: errors in the files") are also still open.
- **Questions:** Confirm agreed rate cards (with volume tiers and corrected UPS/FSG/QSM errors) and attach them as the Appendix before signing.

### CON-3. Payment mode (deposit vs cash-before-dispatch) & duty/tax billing
- **Status:** open
- **Evidence:**
  - Art. 5.3 ("cash payment accounts"): SG LINK **holds dispatch** until payment is received after actual weighing/measuring at the warehouse.
  - Art. 5.2 ("deposited accounts"): invoices issued every Tuesday, payable within 7 days; SG LINK can demand early payment if freight exceeds the deposit.
  - Art. 5.3.3: SG LINK may change payment terms on **7 days' notice**.
  - Art. 5 does not mention how **duties, import taxes, PDDP surcharges, IOSS fees, or DDP fees** are invoiced.
- **Questions:**
  1. What deposit amount is required to use weekly Tuesday invoicing (Art. 5.2) instead of pay-before-dispatch (Art. 5.3)?
  2. Are duties, taxes, and DDP/PDDP/IOSS fees billed on the same Tuesday invoice, itemized per tracking number, and accompanied by customs receipts/proof?

### CON-4. Multi-merchant pickup addresses
- **Status:** open
- **Evidence:** Art. 2.1–2.2 state pickup/drop-off locations are agreed between Party A and Party B; `meeting-2026-12-02.md` §9.
- **Questions:** Confirm the contract covers pickups from multiple independent Vietnamese merchant/workshop addresses (not one BorderTabby warehouse), and clarify whether "10+ parcels free pickup" applies per shop or per run.

### CON-5. Express compensation cap lowered (US$150 vs US$200) & SGL freight refund
- **Status:** open
- **Evidence:**
  - Contract Art. 4.5 caps Express (`DHL`, `FedEx`, `UPS`, `FSG`, `USG`, `DSG`) at **US$150**, whereas `docs/markets/sources/shipx/BorderTabby_Proposal_ShipX-27.11.2026.pdf` (p. 5) and the FSG/UPS rate cards state **US$200**.
  - Contract Art. 4.5 caps `SGL` at VND 900,000 (*"declared invoice value or actual value of product, whichever is smaller"*), whereas SGL Terms A25 say VND 900,000 **including freight**.
- **Questions:**
  1. Why was the Express cap reduced from US$200 to US$150?
  2. For lost parcels, is freight refunded on top of the product compensation cap?
  3. What are the surcharge rates and caps for the Value-Added Compensation Service (Art. 4.6)?

### CON-6. Unworkable recipient CCTV rule & sender camera/photo proof
- **Status:** open
- **Evidence:**
  - Art. 4.1.2 (*"delivered but recipient does not receive"*): *"Customers extract CCTV (camera) at the time of delivery as recorded in the system and provide it to SG LINK."*
  - Art. 4.1.4 bullet 3 exempts SG LINK if the sender *"cannot provide image information, camera... as requested"* to prove sending/damage.
- **Questions:**
  1. For overseas B2C residential buyers, CCTV footage is rarely available. Can Art. 4.1.2 be aligned with Art. 4.3 Case 1 (buyer complaint history + seller refund proof) or carrier GPS/POD review?
  2. What packing/handoff photo or video evidence must our merchants retain to satisfy Art. 4.1.4?

### CON-7. Short dispute window (7 days) & long non-delivery claim timelines
- **Status:** open
- **Evidence:**
  - Art. 4.2: complaints for damage, deterioration, and **freight rates** must be filed within **7 days from delivery** (2 months from acceptance for loss).
  - Art. 4.3: non-delivery claims require waiting **30 working days** (~6 weeks) after SG LINK receives the goods, then **7 working days** (with buyer chat/email + refund proof) or **60 working days** (~3 months) without it—and **always 60 working days** for **Germany, UK**, and lanes >12–15 working days.
- **Questions:**
  1. Since invoices are weekly (Tuesday, Art. 5.2), can freight/weight billing disputes be measured from the **invoice date** (e.g. 14–30 days) rather than 7 days from delivery?
  2. Can the 30 + 60 working day non-delivery timeline for DE/UK/long lanes be shortened when carrier tracking shows no movement?

### CON-8. Reimbursement method (credit note vs cash)
- **Status:** open
- **Evidence:** Art. 4.4.1 (credit offset against next shipments within 90 days), Art. 4.4.2 (bank refund within 15 working days), Art. 4.4.3 (deducted from next payment period).
- **Question:** Who chooses between freight credit (4.4.1) and cash refund (4.4.2)?

### CON-9. Returns vs destruction contradiction
- **Status:** open
- **Evidence:** Art. 3.3 and Art. 4.1.3 state undeliverable or refused parcels are returned to Vietnam at Party A's full expense (return freight + VN import duties/fees). However, QSM Terms A30 state EU DDP undeliverables are **abandoned/destroyed** (never returned), and SGL Terms A29 destroy US undeliverables after 30 days.
- **Questions:** Per service (`QSM`, `SGL`, `FSG`, `UPS`), clarify which undeliverables are destroyed vs returned to Vietnam, and confirm we receive the original export declaration number for duty-free VN re-import.

### CON-10. Missing DDP/IOSS/IOR terms & broad customs indemnity (Art. 6)
- **Status:** open
- **Evidence:** Art. 6.1–6.4 impose broad indemnity on Party A for any customs, sanctions, or inaccurate declaration claims, even after SG LINK accepts the parcel. Meanwhile, the contract makes **no mention** of SGL's *"duties and taxes included under USD 200"* claim, EU IOSS filing, or who acts as **Importer of Record (IOR)** and customs declarant.
- **Questions:**
  1. Put the IOR, customs declarant, and SGL/QSM DDP terms in writing inside the contract (or Appendix) so Party A is not liable for errors on declarations filed by ShipX/SG LINK or its sub-carriers.
  2. Confirm whether BorderTabby (NL/SG) can appear as seller on the commercial invoice with the VN shop as exporter (`meeting-2026-12-02.md` §1b).

### CON-11. Unilateral 7-day price/surcharge notice
- **Status:** open
- **Evidence:** Art. 1.2 (7 working days for epacket rate changes) and Art. 7.4 (7 calendar days to change rate cards, add fuel/other surcharges, or stop discounts on any service).
- **Question:** For parcels already booked or in transit (and orders priced at checkout), confirm rate/surcharge changes apply only to shipments booked **after** the notice period expires (and ideally negotiate 15–30 days' notice).

### CON-12. Blank Party A fields & governing law / dispute forum
- **Status:** open
- **Evidence:** Contract p. 1 leaves Party A `Title` and `Info of Bank` blank (`………`). Art. 9.4 refers unresolved disputes to a *"competent People's Court"* (Vietnam), with no explicit governing law clause.
- **Question:** Complete Party A details once entity/bank details are settled, and review Art. 9.4 (VN People's Court vs Singapore/SIAC or mutual forum if contracting via Amilo SG).

### CON-13. Account creation form fields (`ShipX-Customer account creation form.xlsx`)
- **Status:** open
- **Questions:**
  1. Should we fill this out for BorderTabby BV (NL) or wait for our SG entity?
  2. Confirm what `Amilo ID` should be left as (assigned by them?) and whether `Registration no./ ABN` accepts NL KvK / VAT (`NL004815212B49`) or SG UEN.

### CON-14. EU PDDP surcharge table (`docs/markets/sources/shipx/Singpost (QSM)_EU_PDDP_Surcharges_16_Countries.xlsx`)
- **Status:** open
- **Evidence:**
  - Column C gives `<= EUR 150` surcharges for all 16 EU DDP countries (EUR 0.50–5.00, except DK `DKK 10.00` and SE `SEK 10.00`).
  - Column D gives `> EUR 150` surcharges for 9 countries (AT `5.00`, BE `5.00`, DE `2.00`, IT `15.00`, MT `10.00`, NL `5.00`, PT `15.00`, SK `10.00`, ES `0.50`), while CY, DK, EE, FI, FR, LU, SE merge across `C:D`.
  - QSM Terms A19 say *"DDP terms, with IOSS mandatory"*, yet EU IOSS legally applies only up to EUR 150.
- **Questions:**
  1. For shipments **> EUR 150** to those 9 countries, how are VAT and duties cleared and billed without IOSS (DDP billed back to us at actual VAT + duty, or DDU)?
  2. For the 7 merged countries (`CY, DK, EE, FI, FR, LU, SE`), are parcels > EUR 150 refused, sent DDU, or handled DDP at the Column C surcharge?
  3. Which FX rate and date converts the EUR, DKK, and SEK PDDP surcharges (plus the EUR 3 duty and EUR 2 handling fee) into VND on the invoice?
