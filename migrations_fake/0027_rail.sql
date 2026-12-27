-- The fake payout rail (docs/design-payouts.md §7).

CREATE TYPE fake_vendor.rail_fake_status AS ENUM ('pending', 'paid', 'failed', 'returned');
CREATE TYPE fake_vendor.rail_fake_fault AS ENUM (
    'fail_500', 'fail_500_after_work', 'timeout_after_work', 'account_refused'
);

CREATE TABLE fake_vendor.rail_fake_account (
    name text PRIMARY KEY,
    keyed boolean NOT NULL,
    webhook_url text,
    webhook_secret text NOT NULL
);

-- A transfer sent twice to an account without keys is two rows with one key: the money
-- left twice.
CREATE TABLE fake_vendor.rail_fake_transfer (
    id text PRIMARY KEY,
    account text NOT NULL REFERENCES fake_vendor.rail_fake_account (name),
    reference text NOT NULL,
    sent_key text NOT NULL,
    amount text NOT NULL,
    currency text NOT NULL,
    holder text NOT NULL,
    bank text NOT NULL,
    last_four text NOT NULL,
    status fake_vendor.rail_fake_status NOT NULL,
    failure text,
    created_at timestamptz NOT NULL,
    CHECK ((status IN ('failed', 'returned')) = (failure IS NOT NULL))
);

CREATE INDEX rail_fake_transfer_by_reference
    ON fake_vendor.rail_fake_transfer (account, reference);

CREATE TABLE fake_vendor.rail_fake_event (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id text NOT NULL UNIQUE,
    transfer_id text NOT NULL REFERENCES fake_vendor.rail_fake_transfer (id),
    kind fake_vendor.rail_fake_status NOT NULL CHECK (kind <> 'pending'),
    failure text,
    occurred_at timestamptz NOT NULL
);

-- What the next transfer meets, once.
CREATE TABLE fake_vendor.rail_fake_scripted (
    account text PRIMARY KEY REFERENCES fake_vendor.rail_fake_account (name),
    fault fake_vendor.rail_fake_fault NOT NULL
);
