-- What the carriers bill us (docs/design-carrier-invoices.md §3, §4): the files
-- a person uploads, raw, and the invoices, lines and charges read from them.
-- Nothing here is ever changed: a carrier corrects an invoice with a new one.

ALTER TYPE public.account_kind ADD VALUE 'carrier_suspense';
ALTER TYPE public.message_type ADD VALUE 'carrier_invoice_inbox_stored';
ALTER TYPE public.message_type ADD VALUE 'carrier_invoice_line_received';
ALTER TYPE public.consumer_name ADD VALUE 'carrier_invoice_decode';

CREATE TYPE public.carrier_charge_group AS ENUM (
    'carriage',
    'duty_paid_fee',
    'border',
    'other'
);

CREATE TABLE public.carrier_invoice_inbox (
    id uuid PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES public.carrier_account (id),
    body_sha256 text NOT NULL,
    body bytea NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    received_at timestamp with time zone NOT NULL,
    UNIQUE (account_id, body_sha256)
);

CREATE TABLE public.carrier_invoice (
    id uuid PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES public.carrier_account (id),
    vendor_invoice_no text NOT NULL,
    original_invoice_no text,
    currency public.currency NOT NULL,
    stated_numerator numeric NOT NULL,
    stated_denominator numeric NOT NULL CHECK (stated_denominator > 0),
    gap_numerator numeric NOT NULL,
    gap_denominator numeric NOT NULL CHECK (gap_denominator > 0),
    invoiced_on date NOT NULL,
    due_on date NOT NULL,
    inbox_id uuid NOT NULL REFERENCES public.carrier_invoice_inbox (id),
    recorded_at timestamp with time zone NOT NULL,
    UNIQUE (account_id, vendor_invoice_no),
    CONSTRAINT carrier_invoice_exact_whole CHECK (
        scale(stated_numerator) = 0 AND scale(stated_denominator) = 0
        AND scale(gap_numerator) = 0 AND scale(gap_denominator) = 0
    )
);

COMMENT ON COLUMN public.carrier_invoice.stated_numerator IS 'numeric on purpose: an amount up to a bigint of our minor units, counted in the carrier''s finer ones, can outgrow bigint';
COMMENT ON COLUMN public.carrier_invoice.stated_denominator IS 'numeric on purpose: see stated_numerator';
COMMENT ON COLUMN public.carrier_invoice.gap_numerator IS 'numeric on purpose: see stated_numerator. The stated total less the exact sum of the lines';
COMMENT ON COLUMN public.carrier_invoice.gap_denominator IS 'numeric on purpose: see stated_numerator';

CREATE TABLE public.carrier_invoice_line (
    id uuid PRIMARY KEY,
    invoice_id uuid NOT NULL REFERENCES public.carrier_invoice (id),
    line_no integer NOT NULL CHECK (line_no >= 1),
    tracking_number text,
    billed_weight_g integer CHECK (billed_weight_g >= 0),
    description text NOT NULL,
    UNIQUE (invoice_id, line_no)
);

CREATE TABLE public.carrier_invoice_charge (
    line_id uuid NOT NULL REFERENCES public.carrier_invoice_line (id),
    charge_no integer NOT NULL CHECK (charge_no >= 1),
    charge_group public.carrier_charge_group NOT NULL,
    charge_code text NOT NULL,
    name text NOT NULL,
    amount_minor bigint NOT NULL,
    exact_numerator numeric NOT NULL,
    exact_denominator numeric NOT NULL CHECK (exact_denominator > 0),
    rounding public.rounding_mode NOT NULL,
    tax_minor bigint NOT NULL,
    PRIMARY KEY (line_id, charge_no),
    CONSTRAINT carrier_invoice_charge_exact_whole CHECK (
        scale(exact_numerator) = 0 AND scale(exact_denominator) = 0
    )
);

COMMENT ON COLUMN public.carrier_invoice_charge.exact_numerator IS 'numeric on purpose: an amount up to a bigint of our minor units, counted in the carrier''s finer ones, can outgrow bigint';
COMMENT ON COLUMN public.carrier_invoice_charge.exact_denominator IS 'numeric on purpose: see exact_numerator';

-- A file that holds an invoice we have, with other content: for a person,
-- nothing booked.
CREATE TABLE public.carrier_invoice_conflict (
    invoice_id uuid NOT NULL REFERENCES public.carrier_invoice (id),
    inbox_id uuid NOT NULL REFERENCES public.carrier_invoice_inbox (id),
    detail text NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    PRIMARY KEY (invoice_id, inbox_id)
);

CREATE TRIGGER carrier_invoice_inbox_append_only BEFORE DELETE OR UPDATE ON public.carrier_invoice_inbox FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER carrier_invoice_append_only BEFORE DELETE OR UPDATE ON public.carrier_invoice FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER carrier_invoice_line_append_only BEFORE DELETE OR UPDATE ON public.carrier_invoice_line FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER carrier_invoice_charge_append_only BEFORE DELETE OR UPDATE ON public.carrier_invoice_charge FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER carrier_invoice_conflict_append_only BEFORE DELETE OR UPDATE ON public.carrier_invoice_conflict FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
