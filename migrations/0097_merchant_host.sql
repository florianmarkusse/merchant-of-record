-- A merchant's own address for its storefront or its checkout (docs/design-in-shop.md §3).

ALTER TYPE public.aggregate_type ADD VALUE 'merchant_host';
ALTER TYPE public.message_type ADD VALUE 'host_look_due';
ALTER TYPE public.message_type ADD VALUE 'host_doubted';
ALTER TYPE public.consumer_name ADD VALUE 'host_look';

CREATE TYPE public.host_use AS ENUM ('storefront', 'checkout');
CREATE TYPE public.host_state AS ENUM ('asked', 'pointing', 'serving', 'ended');
CREATE TYPE public.host_finding AS ENUM ('elsewhere', 'not_open', 'anothers', 'open');

CREATE TABLE public.merchant_host (
    id uuid PRIMARY KEY,
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    host text NOT NULL,
    used_for public.host_use NOT NULL,
    state public.host_state NOT NULL,
    -- The name its record points to, below ours: a record left behind proves nothing
    -- for another merchant.
    dns_label text NOT NULL UNIQUE CHECK (dns_label ~ '^to-[a-z2-7]{26}$'),
    look_number integer NOT NULL CHECK (look_number >= 1), -- of the look that is due
    finding public.host_finding, -- of the last look that had an answer
    found text, -- where the record led, if not to us
    looked_at timestamp with time zone,
    changed_at timestamp with time zone NOT NULL, -- its state
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT merchant_host_name_check CHECK (
        host ~ '^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.){2,}[a-z0-9-]*[a-z][a-z0-9-]*$'
        AND length(host) <= 253
    ),
    CONSTRAINT merchant_host_look_check CHECK (
        (finding IS NULL) = (looked_at IS NULL)
        AND (found IS NULL OR finding = 'elsewhere')
    )
);

-- One for each use, and a name is one merchant's as soon as its record shows whose.
-- Before that any may ask for it, or whoever does not own it could keep it from its owner.
CREATE UNIQUE INDEX merchant_host_one_of_a_use
    ON public.merchant_host (merchant_id, used_for) WHERE state <> 'ended';
CREATE UNIQUE INDEX merchant_host_held
    ON public.merchant_host (host) WHERE state IN ('pointing', 'serving');
CREATE INDEX merchant_host_name ON public.merchant_host (host);

-- Every state it was in: the highest number is the one it has.
CREATE TABLE public.merchant_host_change (
    merchant_host_id uuid NOT NULL REFERENCES public.merchant_host (id),
    number integer NOT NULL CHECK (number >= 1),
    state public.host_state NOT NULL,
    changed_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (merchant_host_id, number)
);
CREATE TRIGGER merchant_host_change_append_only BEFORE DELETE OR UPDATE ON public.merchant_host_change FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
