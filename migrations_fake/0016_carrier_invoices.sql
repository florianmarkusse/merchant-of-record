-- The fake carrier bills its labels (docs/design-carrier-invoices.md §8).

-- What it prices a bill from. The labels made before this get a small parcel
-- with nothing due at the border: what they were booked with was not kept.
ALTER TABLE fake_vendor.carrier_shipment
    ADD COLUMN weight_g integer NOT NULL DEFAULT 500 CHECK (weight_g > 0),
    ADD COLUMN volumetric_weight_g integer NOT NULL DEFAULT 500
        CHECK (volumetric_weight_g >= 0),
    ADD COLUMN duties_paid boolean NOT NULL DEFAULT false,
    ADD COLUMN goods_value_vnd bigint NOT NULL DEFAULT 0
        CHECK (goods_value_vnd >= 0);

ALTER TABLE fake_vendor.carrier_shipment
    ALTER COLUMN weight_g DROP DEFAULT,
    ALTER COLUMN volumetric_weight_g DROP DEFAULT,
    ALTER COLUMN duties_paid DROP DEFAULT,
    ALTER COLUMN goods_value_vnd DROP DEFAULT;

CREATE TYPE fake_vendor.carrier_bill_kind AS ENUM ('transport', 'customs');

-- One invoice. A number given out again with other content is a new version.
CREATE TABLE fake_vendor.carrier_bill (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    flavour fake_vendor.carrier_flavour NOT NULL,
    account text NOT NULL,
    number text NOT NULL,
    version integer NOT NULL CHECK (version >= 1),
    kind fake_vendor.carrier_bill_kind NOT NULL,
    original_number text,
    currency character(3) NOT NULL,
    total_hundredths bigint NOT NULL,
    invoiced_on date NOT NULL,
    due_on date NOT NULL,
    UNIQUE (flavour, account, number, version)
);

-- One row of an invoice's file. The label is not a foreign key: a bill can
-- name one nobody made, or none.
CREATE TABLE fake_vendor.carrier_bill_line (
    bill_seq bigint NOT NULL REFERENCES fake_vendor.carrier_bill (seq),
    line_no integer NOT NULL CHECK (line_no >= 1),
    tracking_number text,
    service text NOT NULL,
    weight_g integer CHECK (weight_g > 0),
    volumetric_weight_g integer CHECK (volumetric_weight_g >= 0),
    measured_weight_g integer CHECK (measured_weight_g > 0),
    PRIMARY KEY (bill_seq, line_no)
);

CREATE INDEX carrier_bill_line_by_label
    ON fake_vendor.carrier_bill_line (tracking_number);

-- A charge of a line, in hundredths of the currency's major unit, whatever
-- the currency.
CREATE TABLE fake_vendor.carrier_bill_charge (
    bill_seq bigint NOT NULL,
    line_no integer NOT NULL,
    charge_no integer NOT NULL CHECK (charge_no >= 1),
    code text NOT NULL,
    name text NOT NULL,
    net_hundredths bigint NOT NULL,
    tax_hundredths bigint NOT NULL,
    PRIMARY KEY (bill_seq, line_no, charge_no),
    FOREIGN KEY (bill_seq, line_no)
        REFERENCES fake_vendor.carrier_bill_line (bill_seq, line_no)
);
