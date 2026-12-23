# Carrier sourcing: findings and next steps

Status: the carrier-sourcing worklist, until the first carrier is chosen
(`design-logistics.md` §2, §8b). The data is in `docs/markets/`
(`design-markets-data.md`): which rate cards are loaded and from what
source is `rate_cards.csv` and `providers.csv`, and every question sent
to a provider, with its status, is `questions.csv`. Run
`uv run scripts/markets.py build` and open `docs/markets.html` for the
current comparison.

Findings so far, all on list prices (no account discount yet):

- Indicative 0.5 kg prices (US$, before fuel): VIO 7-16, J&T 16-26, DHL
  54-73, UPS 62-95, FedEx IP 89-121. For light parcels the economy lines
  win by far; the open question for them is duty-paid delivery.
- J&T's 14-Nov-2026 quote (fuel and VAT included, duties unpaid) costs
  at 0.5 kg US$10 to SG, 17-25 to KR, AU, TH and MY/PH/ID, 27-36 to GB,
  JP and US, and 42-54 to the EU: cheap to SG, dear to the EU
  (`sources/jt_intl/README.md`; follow-up q45).
- ShipX's cards (01-Dec-2026, `sources/shipx/README.md`; meeting q47):
  - QSM, its SingPost line, is the cheapest loaded economy price to MY,
    TH, PH and ID (US$7-10 at 0.5 kg, about 20-25% below VIO Extra), but
    duties unpaid, so TH and ID are not sellable on it yet.
  - To GB, AU, JP and DE VIO's main routes stay about 30-50% cheaper; no
    QSM to SG.
  - SGL to the US is US$10 at 0.25 kg and US$18 at 0.5 kg, duties said to
    be included: the only duty-paid economy line to the US. The price is
    hardly possible with the 29% duty on apparel paid on the true value, so
    importer of record and valuation come first (q47).
  - In a poly mailer (XS mailer, 0.25 kg) VIO Clothing bills actual
    weight and ShipX volumetric: GB US$7 against QSM 20, DE 9 against 24,
    AU 9 against 18. To the US Clothing is US$11 plus about 7 duty at the
    door against SGL's 19, so SGL's price lead holds for small boxes only;
    its edge there is being duty-paid. QSM still wins to MY, TH, PH and ID.
  - Resold UPS and FedEx cost 40-75% less than the direct list prices,
    but their DDP fees (UPS VND 1,000,000, FedEx US$25 minimum) are above
    UPS's own VND 600,425, and DDP express stays at US$53-92 at 0.5 kg.
- FedEx (q02) and UPS (q03) wait until we have business accounts.

## The user's own work

Decisions, accounts and replies, which no session can do, so they have no
tier. They share one numbering with the steps below.

### 1. Decide which company holds the carrier accounts

Blocks the account step. A DHL, FedEx or UPS business account in
Vietnam normally needs a registered company with a Vietnamese tax code.
The holder also decides whose EU IOSS and UK VAT numbers go on the
shipments, and whether FedEx's 2.5% third-party billing surcharge
applies (when a non-VN entity pays). Options: a VN entity, a SG entity
paying through third-party billing, or none yet. It is part of the
entity decision (`design-psp-integration.md` §10).

### 2. Open business accounts at DHL, FedEx and UPS

Done by the logistics lead (Claude cannot create accounts). An account
gives the full rate files, online quotes and usually a small standard
discount; the real discount still comes from a sales rep, so use the
account as the door to sales and send q02 and q03 from it.

Request quotes in one comparable shape, so they load as `quote` rate
cards:

- Parcels: 0.25, 0.5, 1, 2 and 5 kg, non-documents.
- Destinations: SG, MY, TH, PH, ID, JP, KR, AU, US, DE, GB.
- Volumes: 500, 5,000 and 50,000 parcels a month.
- Ask for: discount on freight, the duty-paid fee and its minimum,
  fuel basis, and the zone of each destination.

Save every quote in `docs/markets/sources/<provider>/`.

### 5. Follow up on the requests in flight

About a week after sending (around 14-Nov-2026), follow up by WhatsApp,
Zalo or phone where there is no reply. Contacts are in `questions.csv`
and `providers.csv`. When a reply arrives: save it in
`docs/markets/sources/<provider>/`, set the question to `answered`, and
load the rates and answers. The answers that matter most are duty-paid
delivery (who pays duties, under whose tax numbers), API and webhooks,
pickup in Ho Chi Minh City, and returns.

## Steps

### 3. Build an all-in cost comparison

`markets.html#all-in` and the `All-in` sheet: per reference parcel
(`scenarios.csv`: 0.25, 0.5, 1, 2, 5 kg at US$25, 40, 60, 100, 200),
destination and rate card, the list price of freight + fuel + per-parcel
fees + the duty-paid fee where `border_charges.csv` says duty or tax is
due. Each cell's tooltip lists its parts. A second table per parcel gives
the freight discount DHL, FedEx IP and UPS Saver list prices need to match
the cheapest economy line that is published, complete and duty-paid.

What it shows (list prices, fuel of 09-Nov-2026):

- Where an economy line works (SG, JP, AU, GB via VIO), the big three
  need a freight discount of about 84-99%. No sales discount gets there;
  the big three are a premium or fallback option, not the default.
- To the EU the duty-paid fee decides: since 01-Jul-2026 every EU parcel
  pays the EUR 3 flat duty, so DHL's VND 600,000 minimum (about US$23) or
  UPS's VND 600,425 always applies. Up to 1 kg that fee alone is more
  than VIO's whole price, so no freight discount is enough; at 2 kg the
  need is 92-99%. The minimum is what to negotiate (q01), more than the
  freight discount. The same fee applies on every US parcel.
- No usable economy line yet to the US, MY, TH, PH, ID or KR: VIO's US
  lines and Extra are not duty-paid (DAP), and J&T's fuel and duty-paid
  terms are unknown. To the US today only the big three (and UPS
  Worldwide Economy at about US$62 for 0.5 kg) are duty-paid. These lanes
  wait on q04 to q08.

Not modelled yet: volumetric weight (actual weight is assumed), remote
areas, returns, discounts (no quotes yet).

Done.

### 4. Check product rules per carrier

Tier: light — reading each carrier's terms into `service_restrictions.csv`
in the shape the finished rows have.

`service_restrictions.csv` now has DHL (VN pages), FedEx and UPS (from the
VN rate PDFs; their web pages block automated reads) and VIO. Findings:

- Wired keyboards and keycaps are fine everywhere. Boards with lithium
  batteries need a pre-approved DHL account, cannot go FedEx International
  Economy, and are checked case by case at VIO.
- Apparel in poly mailers pays an additional handling fee at FedEx
  (VND 679,700) and UPS (VND 423,940): ship in cardboard with them.
- Ceramics: liability is low (DHL 9 SDR/kg in the VN annex, FedEx about
  US$20/kg or US$100, VIO Extra at most VND 1,150,000); no one states a
  fragile exclusion. US-Saver refuses food-contact ceramics (FDA).
- Wood and lacquerware: VIO wants to check them first; DHL, FedEx and UPS
  say nothing. Destination rules (AU) apply either way.

J&T and Asendia were read in Chrome on 10-Nov-2026 (J&T refused-goods
list, terms and compensation policy; Asendia Singapore GTC May 2025,
which Asendia VN links as its terms):

- J&T refuses batteries outright (refused list item 2): no boards with
  lithium batteries. International compensation is capped at US$100
  undeclared or VND 30,000,000 declared.
- Asendia GTC §7.2 treats glass, porcelain and other fragile goods as
  valuables: only by written agreement, otherwise at our own risk with no
  liability at all. Ceramics need that agreement before e-PAQ is usable
  for them.
- Neither says anything about wood, bamboo or lacquerware.

Open: wood and lacquerware everywhere, VIO battery and compensation
terms, J&T Section II batteries, and Asendia's contracting entity,
fragile-goods agreement and packing specifications. q35 now asks only
these (draft, to send with the 14-Nov-2026 follow-ups); FedEx and UPS are
in their drafts (q02, q03).

### 6. Keep weekly values current before any comparison

Tier: light — the same pages read again into the same files.

Fuel for DHL, FedEx and UPS (their surcharge pages, readable in
Chrome), the demand surcharges (loaded 07-Nov-2026: DHL from 01-Oct-2026 to
05-Feb-2027, FedEx from 02-Nov-2026; both can change on notice) and the ECB
display rates in `scripts/markets.py` (06-Nov-2026).

## Not now

- YunExpress directly: VIO is its VN reseller and publishes rates.
- Vietnam Post: about US$65 per kg to Germany, duties unpaid, no API;
  kept only as a public reference price.
- DHL Global Forwarding and DHL Supply Chain: only relevant for
  consolidation into a destination hub or stock held abroad.
