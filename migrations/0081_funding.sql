-- Buying what an approved payout's rail account lacks (docs/design-payouts.md §7).

CREATE TYPE public.payout_funding_wait AS ENUM ('turn', 'rate', 'money');
CREATE TYPE public.payout_conversion_state AS ENUM (
    'requested', 'booked', 'settled', 'refused', 'needs_person', 'given_up'
);

-- An account from before there were conversions gets the guard its transfers have.
ALTER TABLE public.rail_account
    ADD COLUMN convert_guard public.duplicate_guard
        CHECK (convert_guard <> 'compensable'),
    ADD COLUMN uses bigint NOT NULL DEFAULT 0 CHECK (uses >= 0);
WITH locked AS (
    SELECT id FROM public.rail_account ORDER BY id FOR UPDATE
)
UPDATE public.rail_account a SET convert_guard = a.transfer_guard
FROM locked WHERE a.id = locked.id;
ALTER TABLE public.rail_account
    ALTER COLUMN convert_guard SET NOT NULL,
    ALTER COLUMN uses DROP DEFAULT;

COMMENT ON COLUMN public.rail_account.uses IS 'Goes up with every transfer or conversion written on the account: a balance read before that no longer says what is left';

-- An approved payout's way to its transfers. Changed under the payout's lock.
CREATE TABLE public.merchant_payout_funding (
    payout_id uuid PRIMARY KEY REFERENCES public.merchant_payout (id),
    rail_account_id uuid NOT NULL REFERENCES public.rail_account (id),
    most_per_transfer_minor bigint CHECK (most_per_transfer_minor > 0),
    round integer NOT NULL CHECK (round >= 1),
    waits_for public.payout_funding_wait,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL
);

COMMENT ON COLUMN public.merchant_payout_funding.rail_account_id IS 'The rail in force when it was approved, as most_per_transfer_minor';
COMMENT ON COLUMN public.merchant_payout_funding.round IS 'Goes up each time it has to wait. What the rail refused counts only in its own round';

-- One purchase of the payout's currency, or a part of it. Changed under the payout's
-- lock.
CREATE TABLE public.payout_conversion (
    id uuid PRIMARY KEY,
    payout_id uuid NOT NULL REFERENCES public.merchant_payout (id),
    number integer NOT NULL CHECK (number >= 1),
    round integer NOT NULL CHECK (round >= 1),
    rail_account_id uuid NOT NULL REFERENCES public.rail_account (id),
    idempotency_key text NOT NULL UNIQUE,
    sell_currency public.currency NOT NULL,
    buy_currency public.currency NOT NULL CHECK (buy_currency <> sell_currency),
    asked_minor bigint NOT NULL CHECK (asked_minor > 0),
    asked_currency public.currency NOT NULL
        CHECK (asked_currency IN (sell_currency, buy_currency)),
    reference_numerator numeric NOT NULL CHECK (reference_numerator > 0),
    reference_denominator numeric NOT NULL CHECK (reference_denominator > 0),
    market_load_id uuid NOT NULL REFERENCES public.market_load (id),
    request_state public.vendor_request_state NOT NULL,
    sends integer NOT NULL CHECK (sends >= 0),
    state public.payout_conversion_state NOT NULL,
    provider_conversion_id text,
    sold_minor bigint CHECK (sold_minor > 0),
    bought_minor bigint CHECK (bought_minor > 0),
    rate_numerator numeric CHECK (rate_numerator > 0),
    rate_denominator numeric CHECK (rate_denominator > 0),
    converted_at timestamp with time zone,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    UNIQUE (payout_id, number),
    UNIQUE (rail_account_id, provider_conversion_id),
    CONSTRAINT payout_conversion_made CHECK (
        num_nonnulls(provider_conversion_id, sold_minor, bought_minor, rate_numerator,
                     rate_denominator, converted_at)
        = CASE WHEN state IN ('booked', 'settled') THEN 6 ELSE 0 END
    ),
    CONSTRAINT payout_conversion_exact_whole CHECK (
        scale(reference_numerator) = 0 AND scale(reference_denominator) = 0
        AND scale(rate_numerator) = 0 AND scale(rate_denominator) = 0
    )
);

COMMENT ON COLUMN public.payout_conversion.asked_currency IS 'The side that is exact: the one bought, or the one sold where all we hold of it is';
COMMENT ON COLUMN public.payout_conversion.reference_numerator IS 'numeric on purpose: a chain of published rates multiplied exactly can outgrow bigint. Our reference rate, of market_load_id: units bought per unit sold';
COMMENT ON COLUMN public.payout_conversion.reference_denominator IS 'numeric on purpose: see reference_numerator';
COMMENT ON COLUMN public.payout_conversion.rate_numerator IS 'numeric on purpose: a rail may give more digits than bigint holds. The rail''s rate: units bought per unit sold';
COMMENT ON COLUMN public.payout_conversion.rate_denominator IS 'numeric on purpose: see rate_numerator';
COMMENT ON COLUMN public.payout_conversion.updated_at IS 'When its state last changed';

-- While nobody knows whether one was made, no other may count on that account's money.
CREATE UNIQUE INDEX payout_conversion_one_unanswered
    ON public.payout_conversion (rail_account_id)
    WHERE state IN ('requested', 'needs_person');

CREATE TABLE public.payout_conversion_step (
    conversion_id uuid NOT NULL REFERENCES public.payout_conversion (id),
    number integer NOT NULL CHECK (number >= 1),
    state public.payout_conversion_state NOT NULL,
    detail text,
    recorded_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (conversion_id, number)
);

CREATE TRIGGER payout_conversion_step_append_only BEFORE DELETE OR UPDATE ON public.payout_conversion_step FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- The conversion fees of a merchant's orders are cleared by what its runs' entries say.
CREATE INDEX journal_entry_by_payout_run ON public.journal_entry (payout_run_id)
    WHERE payout_run_id IS NOT NULL;
