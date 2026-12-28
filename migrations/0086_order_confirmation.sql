-- A storefront order that sells from the shop's own stock waits for its merchant
-- (docs/design-storefront.md §7).

ALTER TYPE public.message_type ADD VALUE 'order_confirmation_due';
ALTER TYPE public.message_type ADD VALUE 'order_confirmation_confirmed';
ALTER TYPE public.consumer_name ADD VALUE 'order_confirmation_expire';
-- An order its merchant did not have, or did not answer for. Borne as `cancelled`.
ALTER TYPE public.refund_reason ADD VALUE 'out_of_stock';

CREATE TYPE public.order_confirmation_state AS ENUM (
    'awaiting_merchant', 'confirmed', 'out_of_stock', 'timed_out', 'cancelled'
);

-- An order without one waits for nobody. Decided once, under the order's lock.
CREATE TABLE public.order_confirmation (
    order_id uuid PRIMARY KEY REFERENCES public.order_ (id),
    state public.order_confirmation_state NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    decided_by_kind public.actor_kind,
    decided_by_id text,
    decided_at timestamp with time zone,
    CONSTRAINT order_confirmation_decided CHECK (
        num_nonnulls(decided_by_kind, decided_by_id, decided_at)
        = CASE WHEN state = 'awaiting_merchant' THEN 0 ELSE 3 END
    )
);

-- Orders from before: each has its label booked or its shipment made already.
INSERT INTO public.order_confirmation
    (order_id, state, expires_at, decided_by_kind, decided_by_id, decided_at)
SELECT o.id, 'confirmed', o.paid_at + interval '2 days', 'system', 'migration', o.paid_at
FROM public.order_ o
WHERE EXISTS (SELECT 1 FROM public.stock_taking t
              WHERE t.attempt_id = o.attempt_id AND t.quantity_id IS NULL)
ORDER BY o.id;

-- What the merchant said it does not have, whatever its shop says: not sold from the
-- shop's stock until that changes, or the merchant says it has it. No foreign key to the
-- variant, which its shop may take away.
CREATE TABLE public.stock_hold (
    order_id uuid NOT NULL REFERENCES public.order_ (id),
    variant_id uuid NOT NULL,
    held_at timestamp with time zone NOT NULL,
    released_by_kind public.actor_kind,
    released_by_id text,
    released_at timestamp with time zone,
    PRIMARY KEY (order_id, variant_id),
    CONSTRAINT stock_hold_released CHECK (
        num_nonnulls(released_by_kind, released_by_id, released_at) IN (0, 3)
    )
);

CREATE INDEX stock_hold_in_force ON public.stock_hold (variant_id)
    WHERE released_at IS NULL;
