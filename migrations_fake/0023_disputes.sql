-- The fake PSP's disputes (docs/design-disputes.md §5).

CREATE TYPE fake_vendor.psp_fake_dispute_status AS ENUM (
    'inquiry', 'needs_response', 'under_review', 'won', 'lost', 'accepted', 'closed'
);

ALTER TYPE fake_vendor.psp_fake_operation ADD VALUE 'evidence';
ALTER TYPE fake_vendor.psp_fake_operation ADD VALUE 'accept';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'inquiry_opened';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'inquiry_closed';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'dispute_opened';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'dispute_under_review';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'dispute_won';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'dispute_lost';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'dispute_accepted';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'dispute_funds_taken';
ALTER TYPE fake_vendor.psp_fake_event_kind ADD VALUE 'dispute_funds_returned';

-- `holds_funds`: the money is taken from us now, which comes apart from the status
-- while a dispute is open.
CREATE TABLE fake_vendor.psp_fake_dispute (
    id text PRIMARY KEY,
    account text NOT NULL REFERENCES fake_vendor.psp_fake_account (name),
    payment_id text NOT NULL REFERENCES fake_vendor.psp_fake_payment (id),
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    reason text NOT NULL,
    status fake_vendor.psp_fake_dispute_status NOT NULL,
    holds_funds boolean NOT NULL,
    evidence_submitted boolean NOT NULL,
    respond_by timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    CHECK (status NOT IN ('inquiry', 'closed', 'won') OR NOT holds_funds),
    CHECK (status NOT IN ('lost', 'accepted') OR holds_funds)
);

CREATE INDEX psp_fake_dispute_by_account ON fake_vendor.psp_fake_dispute (account, id);
CREATE INDEX psp_fake_dispute_by_payment ON fake_vendor.psp_fake_dispute (payment_id);

-- Once per stage: an inquiry that was answered can still become a dispute.
CREATE TABLE fake_vendor.psp_fake_dispute_evidence (
    dispute_id text NOT NULL REFERENCES fake_vendor.psp_fake_dispute (id),
    of_inquiry boolean NOT NULL,
    explanation text NOT NULL,
    invoice_number text,
    carrier_name text,
    tracking_number text,
    delivered_at timestamptz,
    delivery_address text,
    PRIMARY KEY (dispute_id, of_inquiry)
);

-- The keys of evidence and of acceptances, kept for good.
CREATE TABLE fake_vendor.psp_fake_dispute_key (
    account text NOT NULL REFERENCES fake_vendor.psp_fake_account (name),
    idempotency_key text NOT NULL,
    dispute_id text NOT NULL REFERENCES fake_vendor.psp_fake_dispute (id),
    PRIMARY KEY (account, idempotency_key)
);

-- Set on a dispute's news, with the deadline as it was then; its payment is named too.
ALTER TABLE fake_vendor.psp_fake_event
    ADD COLUMN dispute_id text REFERENCES fake_vendor.psp_fake_dispute (id),
    ADD COLUMN respond_by timestamptz,
    ADD CHECK (num_nonnulls(refund_id, dispute_id) <= 1),
    ADD CHECK ((dispute_id IS NULL) = (respond_by IS NULL));

CREATE INDEX psp_fake_event_by_dispute ON fake_vendor.psp_fake_event (dispute_id);

ALTER TABLE fake_vendor.psp_fake_settlement_line
    ADD COLUMN dispute_id text REFERENCES fake_vendor.psp_fake_dispute (id);

-- Each time money was taken or came back is a line, once: a dispute lost after it was
-- won has three.
CREATE TABLE fake_vendor.psp_fake_dispute_settled (
    event_id text PRIMARY KEY REFERENCES fake_vendor.psp_fake_event (id),
    batch_id text NOT NULL REFERENCES fake_vendor.psp_fake_settlement_batch (id)
);
