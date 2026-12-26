-- A refund's lines in the PSP's settlement, and the credit note
-- (docs/design-refunds.md §5, §6).

ALTER TYPE public.settlement_line_type ADD VALUE 'refund';
ALTER TYPE public.settlement_line_type ADD VALUE 'refund_returned';
ALTER TYPE public.settlement_exception_kind ADD VALUE 'not_refunded';
ALTER TYPE public.message_type ADD VALUE 'refund_try_ended';
ALTER TYPE public.message_type ADD VALUE 'credit_note_issued';
ALTER TYPE public.consumer_name ADD VALUE 'credit_note_issue';

-- A line is of a capture (`attempt_id`) or of a refund, by the PSP's own id for the
-- try it settles.
ALTER TABLE public.settlement_line
    ADD COLUMN refund_id uuid REFERENCES public.refund (id),
    ADD COLUMN provider_refund_id text,
    DROP CONSTRAINT settlement_line_check,
    ADD CONSTRAINT settlement_line_names_what_it_settles CHECK (
        state NOT IN ('waiting', 'booked') OR num_nonnulls(attempt_id, refund_id) = 1
    ),
    ADD CONSTRAINT settlement_line_of_a_refund CHECK (
        refund_id IS NULL OR (provider_refund_id IS NOT NULL AND attempt_id IS NULL)
    );

CREATE INDEX settlement_line_by_refund ON public.settlement_line (refund_id);
CREATE UNIQUE INDEX settlement_line_refund_booked_once
    ON public.settlement_line (refund_id, provider_refund_id, type)
    WHERE state = 'booked' AND refund_id IS NOT NULL;

-- The seller, the merchant and the buyer are the invoice's, which never changes.
CREATE TABLE public.credit_note (
    id uuid PRIMARY KEY,
    refund_id uuid NOT NULL UNIQUE REFERENCES public.refund (id),
    invoice_id uuid NOT NULL REFERENCES public.invoice (id),
    series text NOT NULL REFERENCES public.invoice_series (code),
    number bigint NOT NULL CHECK (number >= 1),
    number_text text NOT NULL,
    issued_at timestamp with time zone NOT NULL,
    currency public.currency NOT NULL,
    total_minor bigint NOT NULL CHECK (total_minor > 0),
    UNIQUE (series, number)
);

CREATE INDEX credit_note_by_invoice ON public.credit_note (invoice_id);

CREATE TABLE public.credit_note_line (
    credit_note_id uuid NOT NULL REFERENCES public.credit_note (id),
    line_no integer NOT NULL CHECK (line_no >= 0),
    section public.invoice_section NOT NULL,
    description text NOT NULL CHECK (description <> ''),
    quantity integer CHECK (quantity > 0),
    amount_minor bigint NOT NULL CHECK (amount_minor >= 0),
    rule_text text,
    source text,
    PRIMARY KEY (credit_note_id, line_no)
);

CREATE TRIGGER credit_note_append_only BEFORE DELETE OR UPDATE ON public.credit_note FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER credit_note_line_append_only BEFORE DELETE OR UPDATE ON public.credit_note_line FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
