-- The fake PSP refunds (docs/design-refunds.md §10).

CREATE TYPE fake_vendor.psp_fake_refund_answer AS ENUM ('at_once', 'pending');

CREATE TYPE fake_vendor.psp_fake_refund_status AS ENUM (
    'pending', 'succeeded', 'failed'
);

ALTER TYPE fake_vendor.psp_fake_operation ADD VALUE 'refund';
ALTER TYPE fake_vendor.psp_fake_fault ADD VALUE 'balance_short';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'refund_succeeded';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'refund_failed';

-- The accounts there are refund at once and in parts, as one set up without saying
-- so does.
ALTER TABLE fake_vendor.psp_fake_account
    ADD COLUMN refunds fake_vendor.psp_fake_refund_answer NOT NULL
        DEFAULT 'at_once',
    ADD COLUMN partial_refunds boolean NOT NULL DEFAULT true;

ALTER TABLE fake_vendor.psp_fake_account
    ALTER COLUMN refunds DROP DEFAULT,
    ALTER COLUMN partial_refunds DROP DEFAULT;

-- A refund sent twice without a key is two rows: the money left twice.
CREATE TABLE fake_vendor.psp_fake_refund (
    id text PRIMARY KEY,
    account text NOT NULL REFERENCES fake_vendor.psp_fake_account (name),
    payment_id text NOT NULL REFERENCES fake_vendor.psp_fake_payment (id),
    reference text NOT NULL,
    idempotency_key text,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    status fake_vendor.psp_fake_refund_status NOT NULL,
    failure text,
    created_at timestamptz NOT NULL,
    UNIQUE (account, idempotency_key),
    CHECK ((status = 'failed') = (failure IS NOT NULL))
);

CREATE INDEX psp_fake_refund_by_reference
    ON fake_vendor.psp_fake_refund (account, reference);
CREATE INDEX psp_fake_refund_by_payment ON fake_vendor.psp_fake_refund (payment_id);

-- Set on a refund's own news; its payment is named too.
ALTER TABLE fake_vendor.psp_fake_event
    ADD COLUMN refund_id text REFERENCES fake_vendor.psp_fake_refund (id),
    ADD COLUMN failure text;
