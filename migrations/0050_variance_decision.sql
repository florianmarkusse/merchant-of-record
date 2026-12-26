-- Who bears a difference a carrier's line left, and a line taken as ours
-- (docs/design-carrier-invoices.md §6). Nothing here is ever changed: a decision
-- is changed by the next one.

CREATE TYPE public.variance_bearer AS ENUM ('ours', 'merchant');
CREATE TYPE public.variance_cause AS ENUM (
    'merchant_weight',
    'merchant_dimensions',
    'merchant_hs_code',
    'merchant_description',
    'merchant_address',
    'our_rate_table',
    'our_duty_rate',
    'unlisted_surcharge',
    'carrier_error',
    'other'
);

-- The highest number of a case is in force. Its key is the guard of two people
-- deciding one case at once.
CREATE TABLE public.variance_decision (
    case_id uuid NOT NULL REFERENCES public.variance_case (id),
    number integer NOT NULL CHECK (number >= 1),
    bearer public.variance_bearer NOT NULL,
    cause public.variance_cause NOT NULL,
    note text NOT NULL,
    passed_on_minor bigint,
    merchant_amount_minor bigint CHECK (merchant_amount_minor <> 0),
    merchant_currency public.currency,
    rate_numerator numeric CHECK (rate_numerator > 0),
    rate_denominator numeric CHECK (rate_denominator > 0),
    market_load_id uuid REFERENCES public.market_load (id),
    rounding public.rounding_mode,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    decided_at timestamp with time zone NOT NULL,
    PRIMARY KEY (case_id, number),
    CONSTRAINT variance_decision_merchants_part CHECK (
        num_nonnulls(passed_on_minor, merchant_amount_minor, merchant_currency,
                     rate_numerator, rate_denominator, market_load_id, rounding)
        = CASE bearer WHEN 'merchant' THEN 7 ELSE 0 END
    ),
    CONSTRAINT variance_decision_merchants_cause CHECK (
        bearer = 'ours'
        OR cause IN ('merchant_weight', 'merchant_dimensions', 'merchant_hs_code',
                     'merchant_description', 'merchant_address')
    ),
    CONSTRAINT variance_decision_other_is_explained CHECK (cause <> 'other' OR note <> ''),
    CONSTRAINT variance_decision_exact_whole CHECK (
        scale(rate_numerator) = 0 AND scale(rate_denominator) = 0
    )
);

COMMENT ON COLUMN public.variance_decision.passed_on_minor IS 'The part of the difference that left carrier_variance, in the case''s currency: all of it, or less for a credit above what the merchant was charged';
COMMENT ON COLUMN public.variance_decision.rate_numerator IS 'numeric on purpose: a chain of published rates multiplied exactly can outgrow bigint. Units of merchant_currency per unit of the case''s currency';
COMMENT ON COLUMN public.variance_decision.rate_denominator IS 'numeric on purpose: see rate_numerator';

-- A line that names no shipment and that we pay for. The other way out of
-- suspense is its match: the line's row lock keeps a line from taking both, and
-- so does the one ledger key they share.
CREATE TABLE public.carrier_invoice_line_taken (
    line_id uuid PRIMARY KEY REFERENCES public.carrier_invoice_line (id),
    cause public.variance_cause NOT NULL,
    note text NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    taken_at timestamp with time zone NOT NULL,
    CONSTRAINT carrier_invoice_line_taken_cause CHECK (
        cause NOT IN ('merchant_weight', 'merchant_dimensions', 'merchant_hs_code',
                      'merchant_description', 'merchant_address')
    ),
    CONSTRAINT carrier_invoice_line_taken_other_is_explained CHECK (cause <> 'other' OR note <> '')
);

CREATE TRIGGER variance_decision_append_only BEFORE DELETE OR UPDATE ON public.variance_decision FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER carrier_invoice_line_taken_append_only BEFORE DELETE OR UPDATE ON public.carrier_invoice_line_taken FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- What a shipment's merchant was charged, and the open cases by their size.
CREATE INDEX variance_case_by_shipment ON public.variance_case (shipment_id);
CREATE INDEX variance_case_by_size ON public.variance_case (currency, abs(difference_minor) DESC, id);
