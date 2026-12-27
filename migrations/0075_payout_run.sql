-- The monthly payout run, its settings and what it writes (docs/design-payouts.md §3 to §5).

CREATE TYPE public.payout_method AS ENUM ('local_transfer', 'swift');
CREATE TYPE public.payout_run_state AS ENUM (
    'waiting_for_rate', 'not_approved', 'no_terms', 'nothing_due', 'carried_over',
    'payout_made'
);
CREATE TYPE public.payout_state AS ENUM ('awaiting_approval');
CREATE TYPE public.reserve_use_reason AS ENUM ('ended', 'debt');

-- What paying in a currency takes, the newest row in force. Only a currency with a row
-- can be a merchant's.
CREATE TABLE public.payout_currency (
    currency public.currency NOT NULL,
    number integer NOT NULL CHECK (number >= 1),
    method public.payout_method NOT NULL,
    minimum_minor bigint NOT NULL CHECK (minimum_minor > 0),
    transfer_fee_minor bigint NOT NULL CHECK (transfer_fee_minor >= 0),
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (currency, number)
);

CREATE TRIGGER payout_currency_append_only BEFORE DELETE OR UPDATE ON public.payout_currency FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Both numbered under the merchant's lock, the newest in force.
CREATE TABLE public.merchant_payout_terms (
    id uuid PRIMARY KEY,
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    number integer NOT NULL CHECK (number >= 1),
    reserve_bps integer NOT NULL CHECK (reserve_bps BETWEEN 0 AND 1000),
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    UNIQUE (merchant_id, number)
);

COMMENT ON COLUMN public.merchant_payout_terms.reserve_bps IS 'Held back of each payout''s new orders, in hundredths of a percent: 0 to 10%';

CREATE TRIGGER merchant_payout_terms_append_only BEFORE DELETE OR UPDATE ON public.merchant_payout_terms FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TABLE public.merchant_payout_destination (
    id uuid PRIMARY KEY,
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    number integer NOT NULL CHECK (number >= 1),
    currency public.currency NOT NULL,
    holder text NOT NULL CHECK (holder <> ''),
    bank text NOT NULL CHECK (bank <> ''),
    account_number bytea NOT NULL,
    sealed_with integer NOT NULL CHECK (sealed_with >= 1),
    last_four text NOT NULL CHECK (last_four ~ '^[0-9A-Z]{4}$'),
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    UNIQUE (merchant_id, number)
);

COMMENT ON COLUMN public.merchant_payout_destination.account_number IS 'Encrypted (mor.sealed), with the key sealed_with names';

CREATE TRIGGER merchant_payout_destination_append_only BEFORE DELETE OR UPDATE ON public.merchant_payout_destination FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- One per merchant and month, written under the merchant's lock. One that waits for an
-- exchange rate is looked at again; any other state is its last.
CREATE TABLE public.merchant_payout_run (
    id uuid PRIMARY KEY,
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    month date NOT NULL CHECK (EXTRACT(day FROM month) = 1),
    state public.payout_run_state NOT NULL,
    left_minor bigint,
    left_currency public.currency,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    UNIQUE (merchant_id, month),
    CONSTRAINT merchant_payout_run_left CHECK (
        num_nonnulls(left_minor, left_currency)
        = CASE WHEN state = 'carried_over' THEN 2 ELSE 0 END
    )
);

COMMENT ON COLUMN public.merchant_payout_run.left_minor IS 'What was too little to pay, after the reserve, in the currency the merchant is paid in';

CREATE FUNCTION public.merchant_payout_run_check() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'DELETE' OR OLD.state <> 'waiting_for_rate'
     OR (NEW.id, NEW.merchant_id, NEW.month, NEW.created_at)
        IS DISTINCT FROM (OLD.id, OLD.merchant_id, OLD.month, OLD.created_at) THEN
    RAISE EXCEPTION 'payout run % is over', OLD.id;
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER merchant_payout_run_over BEFORE DELETE OR UPDATE ON public.merchant_payout_run FOR EACH ROW EXECUTE FUNCTION public.merchant_payout_run_check();

CREATE TABLE public.merchant_payout (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL UNIQUE REFERENCES public.merchant_payout_run (id),
    terms_id uuid NOT NULL REFERENCES public.merchant_payout_terms (id),
    destination_id uuid NOT NULL REFERENCES public.merchant_payout_destination (id),
    state public.payout_state NOT NULL,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    transfer_fee_minor bigint NOT NULL CHECK (transfer_fee_minor >= 0),
    currency public.currency NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL
);

COMMENT ON COLUMN public.merchant_payout.amount_minor IS 'What we send, less transfer_fee_minor already';

-- What a payout takes of the balance in each currency. The rate is absent where that is
-- the currency paid in.
CREATE TABLE public.merchant_payout_part (
    payout_id uuid NOT NULL REFERENCES public.merchant_payout (id),
    currency public.currency NOT NULL,
    payable_minor bigint NOT NULL,
    reserve_minor bigint NOT NULL CHECK (reserve_minor >= 0),
    paid_minor bigint NOT NULL,
    rate_numerator numeric CHECK (rate_numerator > 0),
    rate_denominator numeric CHECK (rate_denominator > 0),
    market_load_id uuid REFERENCES public.market_load (id),
    rounding public.rounding_mode,
    PRIMARY KEY (payout_id, currency),
    CONSTRAINT merchant_payout_part_rate CHECK (
        num_nonnulls(rate_numerator, rate_denominator, market_load_id, rounding)
        IN (0, 4)
    ),
    CONSTRAINT merchant_payout_part_unconverted CHECK (
        rate_numerator IS NOT NULL OR paid_minor = payable_minor - reserve_minor
    ),
    CONSTRAINT merchant_payout_part_exact_whole CHECK (
        scale(rate_numerator) = 0 AND scale(rate_denominator) = 0
    )
);

COMMENT ON COLUMN public.merchant_payout_part.payable_minor IS 'Below zero for a debt set off against the other currencies';
COMMENT ON COLUMN public.merchant_payout_part.paid_minor IS 'payable_minor less reserve_minor, in the currency paid in';
COMMENT ON COLUMN public.merchant_payout_part.rate_numerator IS 'numeric on purpose: a chain of published rates multiplied exactly can outgrow bigint. Units of the payout''s currency per unit of this one';
COMMENT ON COLUMN public.merchant_payout_part.rate_denominator IS 'numeric on purpose: see rate_numerator';

CREATE TRIGGER merchant_payout_part_append_only BEFORE DELETE OR UPDATE ON public.merchant_payout_part FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- The orders a payout released, each once ever.
CREATE TABLE public.merchant_payout_order (
    order_id uuid PRIMARY KEY REFERENCES public.order_ (id),
    payout_id uuid NOT NULL REFERENCES public.merchant_payout (id)
);

CREATE INDEX merchant_payout_order_by_payout ON public.merchant_payout_order (payout_id);

CREATE TRIGGER merchant_payout_order_append_only BEFORE DELETE OR UPDATE ON public.merchant_payout_order FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- What was left of each for the merchant then: what comes later is a deduction.
CREATE TABLE public.merchant_payout_order_amount (
    order_id uuid NOT NULL REFERENCES public.merchant_payout_order (order_id),
    currency public.currency NOT NULL,
    amount_minor bigint NOT NULL,
    PRIMARY KEY (order_id, currency)
);

CREATE TRIGGER merchant_payout_order_amount_append_only BEFORE DELETE OR UPDATE ON public.merchant_payout_order_amount FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TABLE public.reserve_hold (
    id uuid PRIMARY KEY,
    payout_id uuid NOT NULL REFERENCES public.merchant_payout (id),
    currency public.currency NOT NULL,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    ends_at timestamp with time zone NOT NULL,
    UNIQUE (payout_id, currency)
);

CREATE TRIGGER reserve_hold_append_only BEFORE DELETE OR UPDATE ON public.reserve_hold FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- What a run gave back to the balance: all that was left once a hold ended, or part of it
-- against a debt before that.
CREATE TABLE public.reserve_use (
    hold_id uuid NOT NULL REFERENCES public.reserve_hold (id),
    run_id uuid NOT NULL REFERENCES public.merchant_payout_run (id),
    reason public.reserve_use_reason NOT NULL,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    PRIMARY KEY (hold_id, run_id)
);

CREATE TRIGGER reserve_use_append_only BEFORE DELETE OR UPDATE ON public.reserve_use FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- An entry on a merchant's balance names its order, or the run that moved it.
ALTER TABLE public.journal_entry
    ADD COLUMN payout_run_id uuid REFERENCES public.merchant_payout_run (id),
    ADD CONSTRAINT journal_entry_names_one CHECK (
        num_nonnulls(order_id, payout_run_id) <= 1
    );

CREATE OR REPLACE FUNCTION public.ledger_check_entry(checked_entry uuid) RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE
  promised int;
  present int;
  unbalanced currency;
  named uuid;
BEGIN
  SELECT line_count, coalesce(order_id, payout_run_id) INTO promised, named
  FROM journal_entry WHERE id = checked_entry;
  SELECT count(*) INTO present FROM journal_line WHERE entry_id = checked_entry;
  IF present <> promised THEN
    RAISE EXCEPTION 'journal entry % has % lines, not %',
      checked_entry, present, promised;
  END IF;
  SELECT currency INTO unbalanced
  FROM journal_line
  WHERE entry_id = checked_entry
  GROUP BY currency
  HAVING sum(amount_minor) <> 0
  ORDER BY currency
  LIMIT 1;
  IF FOUND THEN
    RAISE EXCEPTION 'journal entry % does not balance in %', checked_entry, unbalanced;
  END IF;
  IF named IS NULL AND EXISTS (
    SELECT 1 FROM journal_line
    WHERE entry_id = checked_entry AND account_kind = 'merchant_payable'
  ) THEN
    RAISE EXCEPTION
      'journal entry % is on a merchant''s balance and names no order or payout run',
      checked_entry;
  END IF;
END $$;
