# ShipX (VN aggregator)

Provider id `shipx`. 28 No. 6 Street, Bay Hien Ward, Ho Chi Minh City;
hotline 1900 633 027. The terms also say SG LINK or SGLINK. Questions q36
(answered by these files), q47 (meeting of 02-Dec-2026; its questions with
reasons and evidence are in `docs/vendors/shipx/meeting-2026-12-02.md`).

Vendor integration docs, contracts, account-creation forms, and question
trackers live in `docs/vendors/shipx/`.

| File | What | Status |
|---|---|---|
| `BorderTabby_Proposal_ShipX-27.11.2026.pdf` | 5-page proposal: services, DDP/IOSS fees, pickup, terms | added 01-Dec-2026; DDP fees, transit of UPS and pickup loaded |
| `Rate Card-Economy Epacket-QSM-01.11.2026.xlsx` | SingPost postal line, 33 price columns, 0.05 to 5 kg, zones with transit | loaded, every break |
| `Rate Card-Direct US-SGL-06.11.2026.xlsx` | own VN→US line; a visible sheet with PSS (peak season surcharge), a hidden one without; rural ZIP list | visible sheet, central area loaded |
| `Rate Card-Regular Express-FSG-19.11.2026.xlsx` | resold FedEx, 0.5 to 20 kg; out-of-delivery-area list | loaded |
| `Rate Card-UPS Vietnam Export-UPS-02.11.2026.xlsx` | resold UPS Saver and Expedited (zone sheet `UPS_VTP`) | non-documents, 0.5 to 20 kg loaded |
| `Singpost (QSM)_EU_PDDP_Surcharges_16_Countries.xlsx` | QSM EU PDDP per-shipment surcharges for the 16 EU DDP countries (`<= EUR 150` and `> EUR 150`) | added 20-Dec-2026; not yet loaded into `surcharges.csv` |

The cards are general price lists, not a discounted offer: no volume
tiers, no validity date. `received_on` is the day the files were added.

## How it is loaded

- QSM is three services, because the duty terms differ by destination:
  `shipx_qsm` (recipient pays), `shipx_qsm_eu_ddp` (16 EU countries, DDP
  with IOSS) and `shipx_qsm_us_ddp` (US, duties prepaid).
- The rate cards say nothing about fuel on QSM and SGL, or VAT on QSM, so
  those totals show as lower bounds (≥). So do UPS and FSG (a residential
  fee is not mentioned) and QSM to the EU (the PDDP surcharge schedule was
  not sent).
- SGL says its price includes US duties and taxes below a declared value
  of US$200. The tables cannot say "duty is in the price", so the
  landed-cost table adds the duty again and overstates SGL; the all-in
  table (carrier charges only) is right if the claim is.
- QSM bills volumetric weight only from 1.30 times actual weight; the
  tables take the greater of the two, so parcels between 1 and 1.3 are
  overstated. No scenario falls there.
- FSG's maximum DDP fee (US$120) is not modelled.

Not loaded: the hidden SGL sheet; SGL rural and military ZIPs (16-44%
dearer; 17,886 ZIP codes, plus PR, AK, HI, Guam and APO/FPO); FSG US
western states (zone D) and southern China; UPS documents, southern China
and above 20 kg; the FSG postcode list; zone rows without an ISO code;
QSM `DM`, which the sheet names Oman.

## Errors and contradictions in the files (asked in q47)

- UPS Expedited FR/DE/IT/NL/GB: from 2 kg the column equals zone 7
  (2 kg VND 2,003,000 against 1,693,000 in zone 6).
- UPS prices fall as weight rises in Zone 3, 4, 10, HK, SG and TW (Saver
  SG VND 699,000 at 0.5 kg, 654,000 at 3 kg); rows carry `ack=q47`.
- FSG: the terms include the demand surcharge, the zone sheet lists one
  per kg. The terms charge pickup under 10 parcels, the proposal says
  express pickup is free. Two columns are both labelled zone E (the US,
  and CA/MX, VND 43,000 cheaper); loaded as `E_US` and `E`.
- Returns: the proposal says parcels can be stored and reshipped; the QSM
  terms say undeliverable EU DDP parcels are destroyed, the SGL terms
  destroy after 30 days in the US.
- SGL compensation: VND 900,000 including freight in the card; the
  proposal says declared value.
- Not in any file: importer of record, entry filer, duty billing, API
  documentation, webhooks, payment terms, contracting entity.
