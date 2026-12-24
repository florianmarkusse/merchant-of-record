-- What carriers said happened to a shipment's parcel, once per carrier event
-- id (docs/plan-shipments.md §7). `shipment.tracking_status` is derived from
-- these rows alone, so they are never changed.

CREATE TYPE public.shipment_event_kind AS ENUM (
    'picked_up',
    'in_transit',
    'held_at_customs',
    'customs_released',
    'delivered',
    'delivery_withdrawn',
    'returning',
    'returned',
    'lost',
    'other'
);

ALTER TYPE public.consumer_name ADD VALUE 'shipment_event_apply';

CREATE TABLE public.shipment_event (
    shipment_id uuid NOT NULL REFERENCES public.shipment (id),
    carrier_event_id text NOT NULL,
    kind public.shipment_event_kind NOT NULL,
    carrier_code text NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    received_at timestamp with time zone NOT NULL,
    inbox_id uuid NOT NULL REFERENCES public.carrier_inbox (id),
    PRIMARY KEY (shipment_id, carrier_event_id)
);

CREATE TRIGGER shipment_event_append_only BEFORE DELETE OR UPDATE ON public.shipment_event FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
