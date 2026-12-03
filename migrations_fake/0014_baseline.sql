-- Squashed baseline schema for fake_vendor.
-- Equivalent to the replaced migration chain on an empty database.

CREATE TYPE fake_vendor.bank_fake_state AS ENUM (
    'pending',
    'booked',
    'lost'
);

CREATE TYPE fake_vendor.carrier_fault_kind AS ENUM (
    'fail_500',
    'timeout_after_work',
    'not_served',
    'undecodable',
    'parts_mismatch',
    'other_currency',
    'already_expired',
    'fail_500_after_work'
);

CREATE TYPE fake_vendor.carrier_fault_operation AS ENUM (
    'rate',
    'book',
    'find',
    'cancel',
    'track'
);

CREATE TYPE fake_vendor.carrier_flavour AS ENUM (
    'keyed',
    'cancellable',
    'plain'
);

CREATE TYPE fake_vendor.carrier_label_state AS ENUM (
    'live',
    'cancelled'
);

CREATE TYPE fake_vendor.carrier_push_state AS ENUM (
    'not_subscribed',
    'delivered',
    'failed'
);

CREATE TYPE fake_vendor.carrier_script AS ENUM (
    'delivered',
    'lost',
    'return',
    'withdrawn'
);

CREATE TYPE fake_vendor.carrier_webhook_payload AS ENUM (
    'fat',
    'thin'
);

CREATE TYPE fake_vendor.duty_fault_kind AS ENUM (
    'fail_500',
    'timeout_after_work',
    'unknown_code',
    'undecodable',
    'specific_duty',
    'preference_note'
);

CREATE TYPE fake_vendor.echo_event_kind AS ENUM (
    'confirmed',
    'archived'
);

CREATE TYPE fake_vendor.echo_fault_kind AS ENUM (
    'fail_500',
    'fail_500_after_work',
    'timeout_after_work',
    'refuse'
);

CREATE TYPE fake_vendor.echo_fault_operation AS ENUM (
    'send',
    'events'
);

CREATE TYPE fake_vendor.echo_flavour AS ENUM (
    'keyed',
    'cancellable',
    'plain'
);

CREATE TYPE fake_vendor.echo_push_state AS ENUM (
    'not_subscribed',
    'delivered',
    'failed'
);

CREATE TYPE fake_vendor.echo_state AS ENUM (
    'live',
    'cancelled'
);

CREATE TYPE fake_vendor.echo_webhook_payload AS ENUM (
    'full',
    'thin'
);

CREATE TYPE fake_vendor.psp_fake_capture AS ENUM (
    'sale',
    'authorise_capture'
);

CREATE TYPE fake_vendor.psp_fake_event_kind AS ENUM (
    'authorised',
    'captured',
    'declined',
    'expired',
    'cancelled'
);

CREATE TYPE fake_vendor.psp_fake_fault AS ENUM (
    'fail_500',
    'fail_500_after_work',
    'timeout_after_work',
    'decline'
);

CREATE TYPE fake_vendor.psp_fake_operation AS ENUM (
    'create',
    'capture',
    'cancel',
    'get',
    'settlements'
);

CREATE TYPE fake_vendor.psp_fake_payload AS ENUM (
    'full',
    'thin'
);

CREATE TYPE fake_vendor.psp_fake_push AS ENUM (
    'not_subscribed',
    'delivered',
    'failed'
);

CREATE TYPE fake_vendor.psp_fake_status AS ENUM (
    'requires_action',
    'authorised',
    'captured',
    'declined',
    'expired',
    'cancelled'
);

CREATE TABLE fake_vendor.bank_fake_account (
    name text NOT NULL,
    currency character(3) NOT NULL,
    balance_minor bigint DEFAULT 0 NOT NULL
);

CREATE TABLE fake_vendor.bank_fake_destination (
    psp_account text NOT NULL,
    currency character(3) NOT NULL,
    bank_account text NOT NULL
);

CREATE TABLE fake_vendor.bank_fake_scripted (
    account text NOT NULL,
    fault text NOT NULL,
    CONSTRAINT bank_fake_scripted_fault_check CHECK ((fault = ANY (ARRAY['fail_500'::text, 'timeout'::text])))
);

CREATE TABLE fake_vendor.bank_fake_transaction (
    seq bigint NOT NULL,
    account text NOT NULL,
    transaction_id text,
    amount_minor bigint NOT NULL,
    description text NOT NULL,
    counterparty text NOT NULL,
    state fake_vendor.bank_fake_state NOT NULL,
    booked_on date,
    balance_after_minor bigint,
    payout_id text,
    faults text[] DEFAULT '{}'::text[] NOT NULL,
    CONSTRAINT bank_fake_transaction_amount_minor_check CHECK ((amount_minor <> 0)),
    CONSTRAINT bank_fake_transaction_check CHECK (((state = 'booked'::fake_vendor.bank_fake_state) = (transaction_id IS NOT NULL))),
    CONSTRAINT bank_fake_transaction_check1 CHECK (((state = 'booked'::fake_vendor.bank_fake_state) = (booked_on IS NOT NULL))),
    CONSTRAINT bank_fake_transaction_check2 CHECK (((state = 'booked'::fake_vendor.bank_fake_state) = (balance_after_minor IS NOT NULL)))
);

ALTER TABLE fake_vendor.bank_fake_transaction ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.bank_fake_transaction_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.carrier_call (
    seq bigint NOT NULL,
    account text NOT NULL,
    service text NOT NULL,
    origin character(2) NOT NULL,
    destination character(2) NOT NULL,
    weight_g integer NOT NULL,
    length_mm integer NOT NULL,
    width_mm integer NOT NULL,
    height_mm integer NOT NULL,
    called_at timestamp with time zone NOT NULL
);

ALTER TABLE fake_vendor.carrier_call ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.carrier_call_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.carrier_fault (
    seq bigint NOT NULL,
    fault fake_vendor.carrier_fault_kind NOT NULL,
    operation fake_vendor.carrier_fault_operation NOT NULL
);

ALTER TABLE fake_vendor.carrier_fault ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.carrier_fault_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.carrier_rate (
    service text NOT NULL,
    destination character(2) NOT NULL,
    currency character(3) NOT NULL,
    base_minor bigint NOT NULL,
    per_kg_minor bigint NOT NULL,
    fuel_bp integer NOT NULL,
    surcharge_minor bigint NOT NULL,
    valid_until timestamp with time zone,
    CONSTRAINT carrier_rate_base_minor_check CHECK ((base_minor >= 0)),
    CONSTRAINT carrier_rate_fuel_bp_check CHECK ((fuel_bp >= 0)),
    CONSTRAINT carrier_rate_per_kg_minor_check CHECK ((per_kg_minor >= 0)),
    CONSTRAINT carrier_rate_surcharge_minor_check CHECK ((surcharge_minor >= 0))
);

CREATE TABLE fake_vendor.carrier_shipment (
    tracking_number text NOT NULL,
    flavour fake_vendor.carrier_flavour NOT NULL,
    account text NOT NULL,
    reference text NOT NULL,
    idempotency_key text,
    service text NOT NULL,
    origin character(2) NOT NULL,
    destination character(2) NOT NULL,
    export_declaration_no text NOT NULL,
    state fake_vendor.carrier_label_state NOT NULL,
    label bytea NOT NULL,
    commercial_invoice bytea NOT NULL,
    created_at timestamp with time zone NOT NULL,
    script fake_vendor.carrier_script NOT NULL
);

CREATE TABLE fake_vendor.carrier_track_event (
    seq bigint NOT NULL,
    id text NOT NULL,
    tracking_number text NOT NULL,
    step integer NOT NULL,
    code text NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    released_at timestamp with time zone NOT NULL,
    push fake_vendor.carrier_push_state NOT NULL
);

ALTER TABLE fake_vendor.carrier_track_event ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.carrier_track_event_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.carrier_webhook (
    flavour fake_vendor.carrier_flavour NOT NULL,
    account text NOT NULL,
    url text NOT NULL,
    secret text NOT NULL,
    payload fake_vendor.carrier_webhook_payload NOT NULL
);

CREATE TABLE fake_vendor.duty_call (
    seq bigint NOT NULL,
    account text NOT NULL,
    destination character(2) NOT NULL,
    origin character(2) NOT NULL,
    hs_code text NOT NULL,
    called_at timestamp with time zone NOT NULL
);

ALTER TABLE fake_vendor.duty_call ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.duty_call_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.duty_fault (
    seq bigint NOT NULL,
    fault fake_vendor.duty_fault_kind NOT NULL
);

ALTER TABLE fake_vendor.duty_fault ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.duty_fault_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.duty_rate (
    destination character(2) NOT NULL,
    hs_prefix text NOT NULL,
    duty_formula text NOT NULL,
    tax_formula text NOT NULL
);

CREATE TABLE fake_vendor.echo (
    id text NOT NULL,
    flavour fake_vendor.echo_flavour NOT NULL,
    reference text NOT NULL,
    idempotency_key text,
    message text NOT NULL,
    state fake_vendor.echo_state NOT NULL,
    created_at timestamp with time zone NOT NULL,
    vendor_account text DEFAULT ''::text NOT NULL
);

CREATE TABLE fake_vendor.echo_event (
    seq bigint NOT NULL,
    id text NOT NULL,
    echo_id text NOT NULL,
    kind fake_vendor.echo_event_kind NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    push fake_vendor.echo_push_state NOT NULL,
    report text
);

ALTER TABLE fake_vendor.echo_event ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.echo_event_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.echo_fault (
    seq bigint NOT NULL,
    flavour fake_vendor.echo_flavour NOT NULL,
    fault fake_vendor.echo_fault_kind NOT NULL,
    operation fake_vendor.echo_fault_operation DEFAULT 'send'::fake_vendor.echo_fault_operation NOT NULL
);

ALTER TABLE fake_vendor.echo_fault ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.echo_fault_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.echo_report (
    name text NOT NULL,
    flavour fake_vendor.echo_flavour NOT NULL,
    vendor_account text NOT NULL,
    body text NOT NULL,
    cut_at timestamp with time zone NOT NULL
);

CREATE TABLE fake_vendor.echo_webhook (
    flavour fake_vendor.echo_flavour NOT NULL,
    vendor_account text NOT NULL,
    url text NOT NULL,
    secret text NOT NULL,
    payload fake_vendor.echo_webhook_payload NOT NULL
);

CREATE SEQUENCE fake_vendor.fake_id
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

CREATE TABLE fake_vendor.psp_fake_account (
    name text NOT NULL,
    capture fake_vendor.psp_fake_capture NOT NULL,
    keyed boolean NOT NULL,
    webhook_url text,
    webhook_secret text,
    webhook_payload fake_vendor.psp_fake_payload,
    CONSTRAINT psp_fake_account_check CHECK (((webhook_url IS NULL) = (webhook_secret IS NULL))),
    CONSTRAINT psp_fake_account_check1 CHECK (((webhook_url IS NULL) = (webhook_payload IS NULL)))
);

CREATE TABLE fake_vendor.psp_fake_capture_key (
    account text NOT NULL,
    idempotency_key text NOT NULL,
    payment_id text NOT NULL
);

CREATE TABLE fake_vendor.psp_fake_carry (
    account text NOT NULL,
    currency character(3) NOT NULL,
    amount_minor bigint NOT NULL,
    CONSTRAINT psp_fake_carry_amount_minor_check CHECK ((amount_minor > 0))
);

CREATE TABLE fake_vendor.psp_fake_charge (
    seq bigint NOT NULL,
    payment_id text NOT NULL,
    reference text NOT NULL,
    amount_minor bigint NOT NULL,
    currency character(3) NOT NULL
);

ALTER TABLE fake_vendor.psp_fake_charge ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.psp_fake_charge_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.psp_fake_event (
    seq bigint NOT NULL,
    id text NOT NULL,
    payment_id text NOT NULL,
    kind fake_vendor.psp_fake_event_kind NOT NULL,
    amount_minor bigint NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    push fake_vendor.psp_fake_push NOT NULL
);

ALTER TABLE fake_vendor.psp_fake_event ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.psp_fake_event_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.psp_fake_fault_next (
    seq bigint NOT NULL,
    account text NOT NULL,
    operation fake_vendor.psp_fake_operation NOT NULL,
    fault fake_vendor.psp_fake_fault NOT NULL
);

ALTER TABLE fake_vendor.psp_fake_fault_next ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.psp_fake_fault_next_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.psp_fake_payment (
    id text NOT NULL,
    account text NOT NULL,
    reference text NOT NULL,
    idempotency_key text,
    amount_minor bigint NOT NULL,
    currency character(3) NOT NULL,
    method text NOT NULL,
    status fake_vendor.psp_fake_status NOT NULL,
    return_url text NOT NULL,
    qr_expires_at timestamp with time zone,
    created_at timestamp with time zone NOT NULL
);

CREATE TABLE fake_vendor.psp_fake_settled (
    payment_id text NOT NULL,
    batch_id text NOT NULL
);

CREATE TABLE fake_vendor.psp_fake_settlement_batch (
    seq bigint NOT NULL,
    id text NOT NULL,
    account text NOT NULL,
    currency character(3) NOT NULL,
    net_minor bigint NOT NULL,
    paid_out_at timestamp with time zone NOT NULL,
    fault text,
    reconciled_at timestamp with time zone NOT NULL
);

ALTER TABLE fake_vendor.psp_fake_settlement_batch ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.psp_fake_settlement_batch_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE fake_vendor.psp_fake_settlement_line (
    seq bigint NOT NULL,
    id text NOT NULL,
    batch_id text NOT NULL,
    type text NOT NULL,
    payment_id text NOT NULL,
    reference text NOT NULL,
    gross_minor bigint NOT NULL,
    fee_minor bigint NOT NULL,
    fault text
);

ALTER TABLE fake_vendor.psp_fake_settlement_line ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME fake_vendor.psp_fake_settlement_line_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

ALTER TABLE ONLY fake_vendor.bank_fake_account
    ADD CONSTRAINT bank_fake_account_pkey PRIMARY KEY (name);

ALTER TABLE ONLY fake_vendor.bank_fake_destination
    ADD CONSTRAINT bank_fake_destination_pkey PRIMARY KEY (psp_account, currency);

ALTER TABLE ONLY fake_vendor.bank_fake_scripted
    ADD CONSTRAINT bank_fake_scripted_pkey PRIMARY KEY (account);

ALTER TABLE ONLY fake_vendor.bank_fake_transaction
    ADD CONSTRAINT bank_fake_transaction_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.carrier_call
    ADD CONSTRAINT carrier_call_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.carrier_fault
    ADD CONSTRAINT carrier_fault_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.carrier_rate
    ADD CONSTRAINT carrier_rate_pkey PRIMARY KEY (service, destination);

ALTER TABLE ONLY fake_vendor.carrier_shipment
    ADD CONSTRAINT carrier_shipment_pkey PRIMARY KEY (tracking_number);

ALTER TABLE ONLY fake_vendor.carrier_track_event
    ADD CONSTRAINT carrier_track_event_id_key UNIQUE (id);

ALTER TABLE ONLY fake_vendor.carrier_track_event
    ADD CONSTRAINT carrier_track_event_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.carrier_track_event
    ADD CONSTRAINT carrier_track_event_tracking_number_step_key UNIQUE (tracking_number, step);

ALTER TABLE ONLY fake_vendor.carrier_webhook
    ADD CONSTRAINT carrier_webhook_pkey PRIMARY KEY (flavour, account);

ALTER TABLE ONLY fake_vendor.duty_call
    ADD CONSTRAINT duty_call_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.duty_fault
    ADD CONSTRAINT duty_fault_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.duty_rate
    ADD CONSTRAINT duty_rate_pkey PRIMARY KEY (destination, hs_prefix);

ALTER TABLE ONLY fake_vendor.echo_event
    ADD CONSTRAINT echo_event_echo_id_kind_key UNIQUE (echo_id, kind);

ALTER TABLE ONLY fake_vendor.echo_event
    ADD CONSTRAINT echo_event_id_key UNIQUE (id);

ALTER TABLE ONLY fake_vendor.echo_event
    ADD CONSTRAINT echo_event_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.echo_fault
    ADD CONSTRAINT echo_fault_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.echo
    ADD CONSTRAINT echo_pkey PRIMARY KEY (id);

ALTER TABLE ONLY fake_vendor.echo_report
    ADD CONSTRAINT echo_report_pkey PRIMARY KEY (name);

ALTER TABLE ONLY fake_vendor.echo_webhook
    ADD CONSTRAINT echo_webhook_pkey PRIMARY KEY (flavour, vendor_account);

ALTER TABLE ONLY fake_vendor.psp_fake_account
    ADD CONSTRAINT psp_fake_account_pkey PRIMARY KEY (name);

ALTER TABLE ONLY fake_vendor.psp_fake_capture_key
    ADD CONSTRAINT psp_fake_capture_key_pkey PRIMARY KEY (account, idempotency_key);

ALTER TABLE ONLY fake_vendor.psp_fake_carry
    ADD CONSTRAINT psp_fake_carry_pkey PRIMARY KEY (account, currency);

ALTER TABLE ONLY fake_vendor.psp_fake_charge
    ADD CONSTRAINT psp_fake_charge_payment_id_key UNIQUE (payment_id);

ALTER TABLE ONLY fake_vendor.psp_fake_charge
    ADD CONSTRAINT psp_fake_charge_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.psp_fake_event
    ADD CONSTRAINT psp_fake_event_id_key UNIQUE (id);

ALTER TABLE ONLY fake_vendor.psp_fake_event
    ADD CONSTRAINT psp_fake_event_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.psp_fake_fault_next
    ADD CONSTRAINT psp_fake_fault_next_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.psp_fake_payment
    ADD CONSTRAINT psp_fake_payment_pkey PRIMARY KEY (id);

ALTER TABLE ONLY fake_vendor.psp_fake_settled
    ADD CONSTRAINT psp_fake_settled_pkey PRIMARY KEY (payment_id);

ALTER TABLE ONLY fake_vendor.psp_fake_settlement_batch
    ADD CONSTRAINT psp_fake_settlement_batch_id_key UNIQUE (id);

ALTER TABLE ONLY fake_vendor.psp_fake_settlement_batch
    ADD CONSTRAINT psp_fake_settlement_batch_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY fake_vendor.psp_fake_settlement_line
    ADD CONSTRAINT psp_fake_settlement_line_id_key UNIQUE (id);

ALTER TABLE ONLY fake_vendor.psp_fake_settlement_line
    ADD CONSTRAINT psp_fake_settlement_line_pkey PRIMARY KEY (seq);

CREATE INDEX carrier_shipment_by_reference ON fake_vendor.carrier_shipment USING btree (flavour, account, reference);

CREATE UNIQUE INDEX carrier_shipment_keyed_once ON fake_vendor.carrier_shipment USING btree (account, idempotency_key) WHERE (flavour = 'keyed'::fake_vendor.carrier_flavour);

CREATE INDEX echo_by_reference ON fake_vendor.echo USING btree (flavour, reference);

CREATE UNIQUE INDEX echo_keyed_once ON fake_vendor.echo USING btree (idempotency_key) WHERE (flavour = 'keyed'::fake_vendor.echo_flavour);

CREATE INDEX psp_fake_payment_by_reference ON fake_vendor.psp_fake_payment USING btree (account, reference);

CREATE UNIQUE INDEX psp_fake_payment_key ON fake_vendor.psp_fake_payment USING btree (account, idempotency_key);

ALTER TABLE ONLY fake_vendor.bank_fake_destination
    ADD CONSTRAINT bank_fake_destination_bank_account_fkey FOREIGN KEY (bank_account) REFERENCES fake_vendor.bank_fake_account(name);

ALTER TABLE ONLY fake_vendor.bank_fake_destination
    ADD CONSTRAINT bank_fake_destination_psp_account_fkey FOREIGN KEY (psp_account) REFERENCES fake_vendor.psp_fake_account(name);

ALTER TABLE ONLY fake_vendor.bank_fake_scripted
    ADD CONSTRAINT bank_fake_scripted_account_fkey FOREIGN KEY (account) REFERENCES fake_vendor.bank_fake_account(name);

ALTER TABLE ONLY fake_vendor.bank_fake_transaction
    ADD CONSTRAINT bank_fake_transaction_account_fkey FOREIGN KEY (account) REFERENCES fake_vendor.bank_fake_account(name);

ALTER TABLE ONLY fake_vendor.carrier_track_event
    ADD CONSTRAINT carrier_track_event_tracking_number_fkey FOREIGN KEY (tracking_number) REFERENCES fake_vendor.carrier_shipment(tracking_number);

ALTER TABLE ONLY fake_vendor.echo_event
    ADD CONSTRAINT echo_event_echo_id_fkey FOREIGN KEY (echo_id) REFERENCES fake_vendor.echo(id);

ALTER TABLE ONLY fake_vendor.echo_event
    ADD CONSTRAINT echo_event_report_fkey FOREIGN KEY (report) REFERENCES fake_vendor.echo_report(name);

ALTER TABLE ONLY fake_vendor.psp_fake_capture_key
    ADD CONSTRAINT psp_fake_capture_key_account_fkey FOREIGN KEY (account) REFERENCES fake_vendor.psp_fake_account(name);

ALTER TABLE ONLY fake_vendor.psp_fake_capture_key
    ADD CONSTRAINT psp_fake_capture_key_payment_id_fkey FOREIGN KEY (payment_id) REFERENCES fake_vendor.psp_fake_payment(id);

ALTER TABLE ONLY fake_vendor.psp_fake_carry
    ADD CONSTRAINT psp_fake_carry_account_fkey FOREIGN KEY (account) REFERENCES fake_vendor.psp_fake_account(name);

ALTER TABLE ONLY fake_vendor.psp_fake_charge
    ADD CONSTRAINT psp_fake_charge_payment_id_fkey FOREIGN KEY (payment_id) REFERENCES fake_vendor.psp_fake_payment(id);

ALTER TABLE ONLY fake_vendor.psp_fake_event
    ADD CONSTRAINT psp_fake_event_payment_id_fkey FOREIGN KEY (payment_id) REFERENCES fake_vendor.psp_fake_payment(id);

ALTER TABLE ONLY fake_vendor.psp_fake_payment
    ADD CONSTRAINT psp_fake_payment_account_fkey FOREIGN KEY (account) REFERENCES fake_vendor.psp_fake_account(name);

ALTER TABLE ONLY fake_vendor.psp_fake_settled
    ADD CONSTRAINT psp_fake_settled_batch_id_fkey FOREIGN KEY (batch_id) REFERENCES fake_vendor.psp_fake_settlement_batch(id);

ALTER TABLE ONLY fake_vendor.psp_fake_settled
    ADD CONSTRAINT psp_fake_settled_payment_id_fkey FOREIGN KEY (payment_id) REFERENCES fake_vendor.psp_fake_payment(id);

ALTER TABLE ONLY fake_vendor.psp_fake_settlement_batch
    ADD CONSTRAINT psp_fake_settlement_batch_account_fkey FOREIGN KEY (account) REFERENCES fake_vendor.psp_fake_account(name);

ALTER TABLE ONLY fake_vendor.psp_fake_settlement_line
    ADD CONSTRAINT psp_fake_settlement_line_batch_id_fkey FOREIGN KEY (batch_id) REFERENCES fake_vendor.psp_fake_settlement_batch(id);
