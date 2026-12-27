-- Approving a payout and sending it through a rail (docs/design-payouts.md §6 to §8).

CREATE TYPE public.rail_provider AS ENUM ('fake');
CREATE TYPE public.rail_status_mode AS ENUM ('push', 'poll');
CREATE TYPE public.rail_event_kind AS ENUM ('paid', 'failed', 'returned');
CREATE TYPE public.payout_transfer_state AS ENUM (
    'requested', 'pending', 'paid', 'failed', 'returned', 'needs_person', 'given_up'
);
CREATE TYPE public.payout_decision AS ENUM ('approved', 'withdrawn');
CREATE TYPE public.payout_withdrawn_reason AS ENUM (
    'balance_changed', 'currency_changed', 'refused'
);

CREATE TABLE public.rail_account (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE CHECK (name <> ''),
    provider public.rail_provider NOT NULL,
    kind public.provider_account_kind NOT NULL,
    base_url text NOT NULL,
    timeout_ms integer NOT NULL CHECK (timeout_ms > 0),
    status_mode public.rail_status_mode NOT NULL,
    transfer_guard public.duplicate_guard NOT NULL
        CHECK (transfer_guard <> 'compensable'),
    poll_interval_s integer NOT NULL CHECK (poll_interval_s > 0),
    webhook_secret text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CHECK (provider <> 'fake' OR kind = 'fake'),
    CHECK (status_mode = 'poll' OR webhook_secret <> '')
);

-- Empty in the rows from before there was a rail: a payout in such a currency cannot be
-- approved until a newer row names one.
ALTER TABLE public.payout_currency
    ADD COLUMN rail_account_id uuid REFERENCES public.rail_account (id),
    ADD COLUMN most_per_transfer_minor bigint CHECK (most_per_transfer_minor > 0),
    ADD CHECK (rail_account_id IS NOT NULL OR most_per_transfer_minor IS NULL);

COMMENT ON COLUMN public.payout_currency.most_per_transfer_minor IS 'A payout above it goes out as several transfers; empty: the rail names no limit';

-- A month is run again when its payout is withdrawn because it no longer fits.
ALTER TABLE public.merchant_payout_run
    ADD COLUMN number integer NOT NULL DEFAULT 1 CHECK (number >= 1);
ALTER TABLE public.merchant_payout_run
    ALTER COLUMN number DROP DEFAULT,
    DROP CONSTRAINT merchant_payout_run_merchant_id_month_key,
    ADD UNIQUE (merchant_id, month, number);

CREATE OR REPLACE FUNCTION public.merchant_payout_run_check() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'DELETE' OR OLD.state <> 'waiting_for_rate'
     OR (NEW.id, NEW.merchant_id, NEW.month, NEW.number, NEW.created_at)
        IS DISTINCT FROM
        (OLD.id, OLD.merchant_id, OLD.month, OLD.number, OLD.created_at) THEN
    RAISE EXCEPTION 'payout run % is over', OLD.id;
  END IF;
  RETURN NEW;
END $$;

-- What became of a payout that waited for approval, once.
CREATE TABLE public.merchant_payout_decision (
    payout_id uuid PRIMARY KEY REFERENCES public.merchant_payout (id),
    decision public.payout_decision NOT NULL,
    reason public.payout_withdrawn_reason,
    destination_id uuid REFERENCES public.merchant_payout_destination (id),
    decided_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    CHECK ((decision = 'withdrawn') = (reason IS NOT NULL)),
    CHECK ((decision = 'approved') = (destination_id IS NOT NULL))
);

COMMENT ON COLUMN public.merchant_payout_decision.destination_id IS 'Where it is sent: the one in force when it was approved';

CREATE TRIGGER merchant_payout_decision_append_only BEFORE DELETE OR UPDATE ON public.merchant_payout_decision FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- One transfer of a payout. Changed under the payout's lock.
CREATE TABLE public.payout_instruction (
    id uuid PRIMARY KEY,
    payout_id uuid NOT NULL REFERENCES public.merchant_payout (id),
    number integer NOT NULL CHECK (number >= 1),
    rail_account_id uuid NOT NULL REFERENCES public.rail_account (id),
    idempotency_key text NOT NULL UNIQUE,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    currency public.currency NOT NULL,
    request_state public.vendor_request_state NOT NULL,
    sends integer NOT NULL CHECK (sends >= 0),
    state public.payout_transfer_state NOT NULL,
    provider_transfer_id text,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    UNIQUE (payout_id, number),
    UNIQUE (rail_account_id, provider_transfer_id)
);

COMMENT ON COLUMN public.payout_instruction.updated_at IS 'When its state last changed';

-- Every step a transfer took, and who or what made it. A step that moves money back to
-- the balance, or out of it again, has a journal entry under its number.
CREATE TABLE public.payout_instruction_step (
    instruction_id uuid NOT NULL REFERENCES public.payout_instruction (id),
    number integer NOT NULL CHECK (number >= 1),
    state public.payout_transfer_state NOT NULL,
    detail text,
    recorded_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (instruction_id, number)
);

CREATE TRIGGER payout_instruction_step_append_only BEFORE DELETE OR UPDATE ON public.payout_instruction_step FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TABLE public.rail_inbox (
    id uuid PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES public.rail_account (id),
    mode public.rail_status_mode NOT NULL,
    body_sha256 text NOT NULL,
    body bytea NOT NULL,
    received_at timestamp with time zone NOT NULL,
    UNIQUE (account_id, body_sha256)
);

CREATE TRIGGER rail_inbox_append_only BEFORE DELETE OR UPDATE ON public.rail_inbox FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- An event that names no transfer of ours, for a person.
CREATE TABLE public.rail_event_unmatched (
    account_id uuid NOT NULL REFERENCES public.rail_account (id),
    vendor_event_id text NOT NULL,
    reference text NOT NULL,
    inbox_id uuid NOT NULL REFERENCES public.rail_inbox (id),
    recorded_at timestamp with time zone NOT NULL,
    PRIMARY KEY (account_id, vendor_event_id)
);

CREATE TRIGGER rail_event_unmatched_append_only BEFORE DELETE OR UPDATE ON public.rail_event_unmatched FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TABLE public.payout_instruction_event (
    instruction_id uuid NOT NULL REFERENCES public.payout_instruction (id),
    vendor_event_id text NOT NULL,
    provider_transfer_id text NOT NULL,
    kind public.rail_event_kind NOT NULL,
    amount_minor bigint NOT NULL,
    currency public.currency NOT NULL,
    failure text,
    occurred_at timestamp with time zone NOT NULL,
    inbox_id uuid NOT NULL REFERENCES public.rail_inbox (id),
    recorded_at timestamp with time zone NOT NULL,
    PRIMARY KEY (instruction_id, vendor_event_id)
);

CREATE TRIGGER payout_instruction_event_append_only BEFORE DELETE OR UPDATE ON public.payout_instruction_event FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
