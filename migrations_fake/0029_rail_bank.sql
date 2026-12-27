-- The fake rail's money at the fake bank (docs/design-payouts.md §10).

-- Which bank account shows what a rail account does in a currency.
CREATE TABLE fake_vendor.rail_fake_bank (
    account text NOT NULL REFERENCES fake_vendor.rail_fake_account (name),
    currency text NOT NULL,
    bank_account text NOT NULL REFERENCES fake_vendor.bank_fake_account (name),
    PRIMARY KEY (account, currency)
);

-- What the bank gets wrong about the rail account's next movement, once.
CREATE TABLE fake_vendor.rail_fake_bank_fault (
    account text PRIMARY KEY REFERENCES fake_vendor.rail_fake_account (name),
    fault text NOT NULL CHECK (
        fault IN ('no_reference', 'rail_id_only', 'charge', 'listed_twice')
    )
);
