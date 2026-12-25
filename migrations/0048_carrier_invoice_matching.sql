-- Which shipment a carrier's line is for, what it clears of what the buyer paid
-- us, and what is left for a person to decide (docs/design-carrier-invoices.md
-- §5, §6).

ALTER TYPE public.message_type ADD VALUE 'carrier_invoice_line_matched';
ALTER TYPE public.consumer_name ADD VALUE 'carrier_invoice_line_match';

-- A line is matched once. The second key is what its clearing rows and cases
-- name, so that they are of the line's own shipment.
CREATE TABLE public.carrier_invoice_line_match (
    line_id uuid PRIMARY KEY REFERENCES public.carrier_invoice_line (id),
    shipment_id uuid NOT NULL REFERENCES public.shipment (id),
    matched_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    UNIQUE (line_id, shipment_id)
);

-- What we held for a shipment's group is cleared once, whole.
CREATE TABLE public.carrier_invoice_clearing (
    shipment_id uuid NOT NULL,
    charge_group public.carrier_charge_group NOT NULL CHECK (charge_group <> 'other'),
    line_id uuid NOT NULL,
    held_minor bigint NOT NULL CHECK (held_minor > 0),
    held_currency public.currency NOT NULL,
    exact_numerator numeric NOT NULL CHECK (exact_numerator >= 0),
    exact_denominator numeric NOT NULL CHECK (exact_denominator > 0),
    cleared_minor bigint NOT NULL CHECK (cleared_minor >= 0),
    cleared_currency public.currency NOT NULL,
    rate_numerator numeric NOT NULL CHECK (rate_numerator > 0),
    rate_denominator numeric NOT NULL CHECK (rate_denominator > 0),
    market_load_id uuid NOT NULL REFERENCES public.market_load (id),
    rounding public.rounding_mode NOT NULL,
    PRIMARY KEY (shipment_id, charge_group),
    FOREIGN KEY (line_id, shipment_id)
        REFERENCES public.carrier_invoice_line_match (line_id, shipment_id),
    CONSTRAINT carrier_invoice_clearing_exact_whole CHECK (
        scale(exact_numerator) = 0 AND scale(exact_denominator) = 0
        AND scale(rate_numerator) = 0 AND scale(rate_denominator) = 0
    )
);

COMMENT ON COLUMN public.carrier_invoice_clearing.exact_numerator IS 'numeric on purpose: the sum of exact quote parts, which can outgrow bigint. What was held before each part was rounded, in minor units of held_currency';
COMMENT ON COLUMN public.carrier_invoice_clearing.exact_denominator IS 'numeric on purpose: see exact_numerator';
COMMENT ON COLUMN public.carrier_invoice_clearing.rate_numerator IS 'numeric on purpose: a chain of published rates multiplied exactly can outgrow bigint. Units of cleared_currency per unit of held_currency';
COMMENT ON COLUMN public.carrier_invoice_clearing.rate_denominator IS 'numeric on purpose: see rate_numerator';

-- What a line's group leaves beyond what it cleared, until a person decides.
CREATE TABLE public.variance_case (
    id uuid PRIMARY KEY,
    line_id uuid NOT NULL,
    charge_group public.carrier_charge_group NOT NULL,
    shipment_id uuid NOT NULL,
    difference_minor bigint NOT NULL CHECK (difference_minor <> 0),
    currency public.currency NOT NULL,
    opened_at timestamp with time zone NOT NULL,
    UNIQUE (line_id, charge_group),
    FOREIGN KEY (line_id, shipment_id)
        REFERENCES public.carrier_invoice_line_match (line_id, shipment_id)
);

CREATE TRIGGER carrier_invoice_line_match_append_only BEFORE DELETE OR UPDATE ON public.carrier_invoice_line_match FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER carrier_invoice_clearing_append_only BEFORE DELETE OR UPDATE ON public.carrier_invoice_clearing FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER variance_case_append_only BEFORE DELETE OR UPDATE ON public.variance_case FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- The match finds a label's lines, and a line's label.
CREATE INDEX carrier_invoice_line_by_tracking_number ON public.carrier_invoice_line (tracking_number) WHERE tracking_number IS NOT NULL;
CREATE INDEX shipment_by_tracking_number ON public.shipment (tracking_number) WHERE tracking_number IS NOT NULL;
CREATE INDEX carrier_request_by_target ON public.carrier_request (target_tracking_number) WHERE target_tracking_number IS NOT NULL;
