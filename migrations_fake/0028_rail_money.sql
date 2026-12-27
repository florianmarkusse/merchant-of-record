-- What the fake payout rail holds for us, and its conversions
-- (docs/design-payouts.md §8). Amounts are in minor units.

ALTER TABLE fake_vendor.rail_fake_account
    ADD COLUMN settles_later boolean NOT NULL DEFAULT false;
ALTER TABLE fake_vendor.rail_fake_account ALTER COLUMN settles_later DROP DEFAULT;

CREATE TABLE fake_vendor.rail_fake_balance (
    account text NOT NULL REFERENCES fake_vendor.rail_fake_account (name),
    currency text NOT NULL,
    amount_minor bigint NOT NULL CHECK (amount_minor >= 0),
    PRIMARY KEY (account, currency)
);

-- One sent twice to an account without keys is two rows with one key.
CREATE TABLE fake_vendor.rail_fake_conversion (
    id text PRIMARY KEY,
    account text NOT NULL REFERENCES fake_vendor.rail_fake_account (name),
    reference text NOT NULL,
    sent_key text NOT NULL,
    sell_currency text NOT NULL,
    sold_minor bigint NOT NULL CHECK (sold_minor > 0),
    buy_currency text NOT NULL,
    bought_minor bigint NOT NULL CHECK (bought_minor > 0),
    rate text NOT NULL,
    settled boolean NOT NULL,
    created_at timestamptz NOT NULL
);

CREATE INDEX rail_fake_conversion_by_reference
    ON fake_vendor.rail_fake_conversion (account, reference);
