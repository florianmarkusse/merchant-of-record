-- The fake PSP settles refunds (docs/design-refunds.md §10).

CREATE TYPE fake_vendor.psp_fake_refund_line AS ENUM ('refund', 'refund_returned');

ALTER TABLE fake_vendor.psp_fake_settlement_line
    ADD COLUMN refund_id text REFERENCES fake_vendor.psp_fake_refund (id);

-- What a refund took and what came back of it are a line each, once.
CREATE TABLE fake_vendor.psp_fake_refund_settled (
    refund_id text NOT NULL REFERENCES fake_vendor.psp_fake_refund (id),
    type fake_vendor.psp_fake_refund_line NOT NULL,
    batch_id text NOT NULL REFERENCES fake_vendor.psp_fake_settlement_batch (id),
    PRIMARY KEY (refund_id, type)
);
