-- Our answers to disputes, and what merchants tell us for them
-- (docs/design-disputes.md §4).

ALTER TYPE public.message_type ADD VALUE 'dispute_answer_decided';
ALTER TYPE public.consumer_name ADD VALUE 'psp_dispute_answer';

CREATE TYPE public.dispute_answer_outcome AS ENUM (
    'on_its_way', 'taken', 'refused', 'needs_person'
);

-- One answer of ours, sent once a person decided it: its evidence, or without any that
-- we accept the dispute. `state` is the request's, as its duplicate guard sees it.
CREATE TABLE public.dispute_answer (
    id uuid PRIMARY KEY,
    dispute_id uuid NOT NULL REFERENCES public.dispute (id),
    number integer NOT NULL CHECK (number >= 1),
    idempotency_key text NOT NULL UNIQUE,
    state public.vendor_request_state NOT NULL,
    sends integer NOT NULL CHECK (sends >= 0),
    outcome public.dispute_answer_outcome NOT NULL,
    of_inquiry boolean,
    detail text,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    completed_at timestamp with time zone,
    UNIQUE (dispute_id, number),
    CONSTRAINT dispute_answer_stage CHECK (
        (outcome = 'taken') = (of_inquiry IS NOT NULL)
    ),
    CONSTRAINT dispute_answer_completed CHECK (
        (outcome = 'on_its_way') = (completed_at IS NULL)
    )
);

COMMENT ON COLUMN public.dispute_answer.of_inquiry IS 'Whether the PSP took it for the inquiry or for the dispute, which can be answered once each';

CREATE UNIQUE INDEX dispute_answer_one_on_its_way
    ON public.dispute_answer (dispute_id) WHERE outcome = 'on_its_way';

CREATE TABLE public.dispute_evidence (
    answer_id uuid PRIMARY KEY REFERENCES public.dispute_answer (id),
    explanation text NOT NULL CHECK (explanation <> ''),
    invoice_number text,
    carrier_name text,
    tracking_number text,
    delivered_at timestamp with time zone,
    delivery_address text
);

-- What the merchant tells us about a dispute, for our evidence.
CREATE TABLE public.dispute_statement (
    dispute_id uuid NOT NULL REFERENCES public.dispute (id),
    number integer NOT NULL CHECK (number >= 1),
    text text NOT NULL CHECK (text <> ''),
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    sent_at timestamp with time zone NOT NULL,
    PRIMARY KEY (dispute_id, number)
);

CREATE TRIGGER dispute_evidence_append_only BEFORE DELETE OR UPDATE ON public.dispute_evidence FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
CREATE TRIGGER dispute_statement_append_only BEFORE DELETE OR UPDATE ON public.dispute_statement FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
