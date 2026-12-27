-- Disputes: where each stands, the money it took, and who bears one that is lost
-- (docs/design-disputes.md §2, §3).

ALTER TYPE public.account_kind ADD VALUE 'dispute_held';
ALTER TYPE public.account_kind ADD VALUE 'dispute_borne';
ALTER TYPE public.aggregate_type ADD VALUE 'dispute';
ALTER TYPE public.message_type ADD VALUE 'psp_disputes_due';
ALTER TYPE public.message_type ADD VALUE 'dispute_event_received';
ALTER TYPE public.message_type ADD VALUE 'dispute_events_wanted';
ALTER TYPE public.message_type ADD VALUE 'dispute_poll_due';
ALTER TYPE public.message_type ADD VALUE 'dispute_opened';
ALTER TYPE public.message_type ADD VALUE 'dispute_funds_moved';
ALTER TYPE public.message_type ADD VALUE 'dispute_ended';
ALTER TYPE public.consumer_name ADD VALUE 'psp_dispute_list';
ALTER TYPE public.consumer_name ADD VALUE 'psp_dispute_poll';
ALTER TYPE public.consumer_name ADD VALUE 'dispute_event_apply';
ALTER TYPE public.consumer_name ADD VALUE 'dispute_refunds_resume';

CREATE TYPE public.dispute_state AS ENUM (
    'inquiry', 'needs_response', 'under_review', 'won', 'lost', 'accepted', 'closed'
);
CREATE TYPE public.dispute_reason AS ENUM (
    'not_received', 'not_as_described', 'fraud', 'unrecognised', 'other'
);
CREATE TYPE public.dispute_event_kind AS ENUM (
    'inquiry_opened', 'inquiry_closed', 'opened', 'under_review', 'won', 'lost',
    'accepted', 'funds_taken', 'funds_returned'
);
CREATE TYPE public.dispute_bearer AS ENUM ('merchant', 'ours');
CREATE TYPE public.dispute_cause AS ENUM (
    'not_received', 'not_as_described', 'fraud', 'unrecognised', 'other'
);

-- Made and changed under its attempt's lock. What it is about never changes; the
-- rest is what its events say so far.
CREATE TABLE public.dispute (
    id uuid PRIMARY KEY,
    psp_account_id uuid NOT NULL REFERENCES public.psp_account (id),
    provider_dispute_id text NOT NULL,
    attempt_id uuid NOT NULL REFERENCES public.payment_attempt (id),
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    currency public.currency NOT NULL,
    state public.dispute_state NOT NULL,
    reason public.dispute_reason NOT NULL,
    vendor_reason text NOT NULL,
    respond_by timestamp with time zone NOT NULL,
    losses integer NOT NULL CHECK (losses >= 0),
    borne_minor bigint NOT NULL CHECK (borne_minor >= 0),
    recorded_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    UNIQUE (psp_account_id, provider_dispute_id),
    CONSTRAINT dispute_borne_is_a_loss CHECK (borne_minor = 0 OR losses > 0)
);

COMMENT ON COLUMN public.dispute.losses IS 'How often its money was booked as lost; a late win undoes the last';
COMMENT ON COLUMN public.dispute.borne_minor IS 'What of it is booked as lost now, in its currency; 0 when nothing is';

CREATE INDEX dispute_by_attempt ON public.dispute (attempt_id);

CREATE TABLE public.dispute_event (
    dispute_id uuid NOT NULL REFERENCES public.dispute (id),
    vendor_event_id text NOT NULL,
    kind public.dispute_event_kind NOT NULL,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    reason public.dispute_reason NOT NULL,
    vendor_reason text NOT NULL,
    respond_by timestamp with time zone NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    inbox_id uuid NOT NULL REFERENCES public.psp_inbox (id),
    recorded_at timestamp with time zone NOT NULL,
    PRIMARY KEY (dispute_id, vendor_event_id)
);

-- Who bears a loss. The highest number is in force while the loss it names stands.
CREATE TABLE public.dispute_decision (
    dispute_id uuid NOT NULL REFERENCES public.dispute (id),
    number integer NOT NULL CHECK (number >= 1),
    loss integer NOT NULL CHECK (loss >= 1),
    bearer public.dispute_bearer NOT NULL,
    cause public.dispute_cause NOT NULL,
    note text NOT NULL,
    lost_minor bigint NOT NULL CHECK (lost_minor > 0),
    fee_minor bigint CHECK (fee_minor >= 0),
    conversion_fee_minor bigint CHECK (conversion_fee_minor >= 0),
    merchant_amount_minor bigint CHECK (merchant_amount_minor >= 0),
    merchant_currency public.currency,
    rate_numerator numeric CHECK (rate_numerator > 0),
    rate_denominator numeric CHECK (rate_denominator > 0),
    market_load_id uuid REFERENCES public.market_load (id),
    rounding public.rounding_mode,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    decided_at timestamp with time zone NOT NULL,
    PRIMARY KEY (dispute_id, number),
    CONSTRAINT dispute_decision_merchants_part CHECK (
        num_nonnulls(fee_minor, conversion_fee_minor, merchant_amount_minor,
                     merchant_currency, rate_numerator, rate_denominator,
                     market_load_id, rounding)
        = CASE bearer WHEN 'merchant' THEN 8 ELSE 0 END
    ),
    CONSTRAINT dispute_decision_merchants_cause CHECK (
        bearer = 'ours' OR cause IN ('not_received', 'not_as_described')
    ),
    CONSTRAINT dispute_decision_other_is_explained CHECK (cause <> 'other' OR note <> ''),
    CONSTRAINT dispute_decision_exact_whole CHECK (
        scale(rate_numerator) = 0 AND scale(rate_denominator) = 0
    )
);

COMMENT ON COLUMN public.dispute_decision.conversion_fee_minor IS 'What of the loss is taken from fx_fee_collected, in the dispute''s currency: the merchant bears lost_minor and fee_minor less this';
COMMENT ON COLUMN public.dispute_decision.rate_numerator IS 'numeric on purpose: a chain of published rates multiplied exactly can outgrow bigint. Units of merchant_currency per unit of the dispute''s currency';
COMMENT ON COLUMN public.dispute_decision.rate_denominator IS 'numeric on purpose: see rate_numerator';

CREATE TRIGGER dispute_event_append_only BEFORE DELETE OR UPDATE ON public.dispute_event FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER dispute_decision_append_only BEFORE DELETE OR UPDATE ON public.dispute_decision FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- How far an account that is polled was asked for its disputes.
CREATE TABLE public.psp_dispute_cursor (
    account_id uuid PRIMARY KEY REFERENCES public.psp_account (id),
    last_listed text,
    started_at timestamp with time zone NOT NULL
);

-- A dispute's line names its payment, whose reference it carries, and the dispute by
-- the PSP's id, as it may come before any news of it.
ALTER TABLE public.settlement_line
    ADD COLUMN provider_dispute_id text,
    ADD CONSTRAINT settlement_line_of_a_dispute CHECK (
        type NOT IN ('dispute', 'dispute_returned')
        OR attempt_id IS NULL OR provider_dispute_id IS NOT NULL
    );

CREATE INDEX settlement_line_by_dispute
    ON public.settlement_line (account_id, provider_dispute_id)
    WHERE provider_dispute_id IS NOT NULL;
