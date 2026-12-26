-- Refunds: what is owed back to a buyer, each try at the PSP, and the capture that
-- makes no order (docs/design-refunds.md §3 to §5).

ALTER TYPE public.account_kind ADD VALUE 'refund_payable';
ALTER TYPE public.account_kind ADD VALUE 'refund_borne';
ALTER TYPE public.aggregate_type ADD VALUE 'refund';
ALTER TYPE public.payment_attempt_state ADD VALUE 'captured_again';
ALTER TYPE public.message_type ADD VALUE 'payment_captured_again';
ALTER TYPE public.message_type ADD VALUE 'refund_requested';
ALTER TYPE public.message_type ADD VALUE 'refund_retried';
ALTER TYPE public.message_type ADD VALUE 'refund_event_received';
ALTER TYPE public.message_type ADD VALUE 'refund_events_wanted';
ALTER TYPE public.message_type ADD VALUE 'refund_poll_due';
ALTER TYPE public.message_type ADD VALUE 'refund_succeeded';
ALTER TYPE public.message_type ADD VALUE 'refund_failed';
ALTER TYPE public.message_type ADD VALUE 'refund_needs_person';
ALTER TYPE public.consumer_name ADD VALUE 'refund_second_capture';
ALTER TYPE public.consumer_name ADD VALUE 'psp_refund_create';
ALTER TYPE public.consumer_name ADD VALUE 'psp_refund_poll';
ALTER TYPE public.consumer_name ADD VALUE 'refund_event_apply';

CREATE TYPE public.refund_reason AS ENUM (
    'withdrawal',
    'defective',
    'not_as_described',
    'cancelled',
    'lost',
    'undeliverable',
    'second_capture'
);
CREATE TYPE public.refund_bearer AS ENUM ('merchant', 'ours');
CREATE TYPE public.refund_state AS ENUM (
    'requested', 'pending', 'succeeded', 'failed', 'needs_person'
);
CREATE TYPE public.refund_event_kind AS ENUM ('succeeded', 'failed');

-- Whether the PSP gives a part back or only the whole. Every account so far is a
-- fake one, which gives parts back.
ALTER TABLE public.psp_account ADD COLUMN partial_refunds boolean NOT NULL DEFAULT true;
ALTER TABLE public.psp_account ALTER COLUMN partial_refunds DROP DEFAULT;

-- `number` is taken under the order's lock, or the attempt's for a capture without
-- an order. Only `state` and `updated_at` change.
CREATE TABLE public.refund (
    id uuid PRIMARY KEY,
    attempt_id uuid NOT NULL REFERENCES public.payment_attempt (id),
    order_id uuid REFERENCES public.order_ (id),
    number integer NOT NULL CHECK (number >= 1),
    reason public.refund_reason NOT NULL,
    bearer public.refund_bearer,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    currency public.currency NOT NULL,
    state public.refund_state NOT NULL,
    passed_on_minor bigint CHECK (passed_on_minor >= 0),
    merchant_amount_minor bigint CHECK (merchant_amount_minor >= 0),
    merchant_currency public.currency,
    rate_numerator numeric CHECK (rate_numerator > 0),
    rate_denominator numeric CHECK (rate_denominator > 0),
    market_load_id uuid REFERENCES public.market_load (id),
    rounding public.rounding_mode,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    requested_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    UNIQUE (attempt_id, number),
    CONSTRAINT refund_second_capture_has_no_order CHECK (
        (reason = 'second_capture') = (order_id IS NULL)
        AND (reason = 'second_capture') = (bearer IS NULL)
    ),
    CONSTRAINT refund_merchants_part CHECK (
        num_nonnulls(passed_on_minor, merchant_amount_minor, merchant_currency,
                     rate_numerator, rate_denominator, market_load_id, rounding)
        = CASE WHEN bearer = 'merchant' THEN 7 ELSE 0 END
    ),
    CONSTRAINT refund_exact_whole CHECK (
        scale(rate_numerator) = 0 AND scale(rate_denominator) = 0
    )
);

COMMENT ON COLUMN public.refund.passed_on_minor IS 'What the merchant bears besides the goods, in the refund''s currency; merchant_amount_minor is the same in the currency of the order''s first line';
COMMENT ON COLUMN public.refund.rate_numerator IS 'numeric on purpose: a chain of published rates multiplied exactly can outgrow bigint. Units of merchant_currency per unit of the refund''s currency';
COMMENT ON COLUMN public.refund.rate_denominator IS 'numeric on purpose: see rate_numerator';

CREATE INDEX refund_by_order ON public.refund (order_id);

-- What a refund gives back of each order line; without a line, what goes back with
-- the order's last unit. The parts of a refund add up to its amount.
CREATE TABLE public.refund_line (
    refund_id uuid NOT NULL REFERENCES public.refund (id),
    line_no integer CHECK (line_no >= 0),
    quantity integer CHECK (quantity >= 1),
    goods_minor bigint NOT NULL CHECK (goods_minor >= 0),
    fees_minor bigint NOT NULL CHECK (fees_minor >= 0),
    conversion_fee_minor bigint NOT NULL CHECK (conversion_fee_minor >= 0),
    shipping_minor bigint NOT NULL CHECK (shipping_minor >= 0),
    duty_paid_fee_minor bigint NOT NULL CHECK (duty_paid_fee_minor >= 0),
    border_minor bigint NOT NULL CHECK (border_minor >= 0),
    tax_minor bigint NOT NULL CHECK (tax_minor >= 0),
    UNIQUE NULLS NOT DISTINCT (refund_id, line_no),
    CONSTRAINT refund_line_units CHECK ((line_no IS NULL) = (quantity IS NULL))
);

-- One try at the PSP. `state` is the request's, as its duplicate guard sees it;
-- `outcome` is what became of the refund it asked for.
CREATE TABLE public.refund_request (
    id uuid PRIMARY KEY,
    refund_id uuid NOT NULL REFERENCES public.refund (id),
    number integer NOT NULL CHECK (number >= 1),
    idempotency_key text NOT NULL UNIQUE,
    state public.vendor_request_state NOT NULL,
    sends integer NOT NULL CHECK (sends >= 0),
    outcome public.refund_state NOT NULL,
    provider_refund_id text,
    detail text,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    completed_at timestamp with time zone,
    UNIQUE (refund_id, number),
    UNIQUE (refund_id, provider_refund_id)
);

CREATE TABLE public.refund_event (
    refund_id uuid NOT NULL REFERENCES public.refund (id),
    vendor_event_id text NOT NULL,
    provider_refund_id text NOT NULL,
    kind public.refund_event_kind NOT NULL,
    amount_minor bigint NOT NULL,
    currency public.currency NOT NULL,
    failure text,
    occurred_at timestamp with time zone NOT NULL,
    inbox_id uuid NOT NULL REFERENCES public.psp_inbox (id),
    recorded_at timestamp with time zone NOT NULL,
    PRIMARY KEY (refund_id, vendor_event_id)
);

CREATE TRIGGER refund_line_append_only BEFORE DELETE OR UPDATE ON public.refund_line FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER refund_event_append_only BEFORE DELETE OR UPDATE ON public.refund_event FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
