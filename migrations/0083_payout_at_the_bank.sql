-- What our bank shows of a payout, and of a carrier's bill we paid
-- (docs/design-payouts.md §10).

CREATE TYPE public.bank_side AS ENUM ('out', 'in');

-- Which of our bank accounts shows what a rail's account does in a currency. Set once.
CREATE TABLE public.rail_bank_account (
    rail_account_id uuid NOT NULL REFERENCES public.rail_account (id),
    currency public.currency NOT NULL,
    bank_account_id uuid NOT NULL REFERENCES public.bank_account (id),
    created_at timestamp with time zone NOT NULL,
    PRIMARY KEY (rail_account_id, currency)
);

CREATE INDEX rail_bank_account_by_bank ON public.rail_bank_account (bank_account_id);

CREATE TRIGGER rail_bank_account_append_only BEFORE DELETE OR UPDATE ON public.rail_bank_account FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- An entry is one thing at most, whichever that is: the primary key is the entry. Every
-- match from before is a PSP's payout, which comes in.
ALTER TABLE public.bank_match
    ALTER COLUMN payout_id DROP NOT NULL,
    ADD COLUMN side public.bank_side NOT NULL DEFAULT 'in',
    ADD COLUMN instruction_id uuid REFERENCES public.payout_instruction (id),
    ADD COLUMN conversion_id uuid REFERENCES public.payout_conversion (id),
    ADD COLUMN carrier text CHECK (carrier <> ''),
    ADD UNIQUE (instruction_id, side),
    ADD UNIQUE (conversion_id, side),
    ADD CONSTRAINT bank_match_one_thing CHECK (
        num_nonnulls(payout_id, instruction_id, conversion_id, carrier) = 1
    ),
    ADD CONSTRAINT bank_match_payout_comes_in CHECK (payout_id IS NULL OR side = 'in'),
    ADD CONSTRAINT bank_match_carrier_is_paid CHECK (carrier IS NULL OR side = 'out');
ALTER TABLE public.bank_match ALTER COLUMN side DROP DEFAULT;

COMMENT ON COLUMN public.bank_match.side IS 'The entry''s: a transfer goes out and may come back in, a conversion''s sold side goes out and its bought side comes in';
