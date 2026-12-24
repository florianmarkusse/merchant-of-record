-- Each time a shipment's status entered a milestone, numbered per shipment and
-- milestone, with the carrier event that brought it there
-- (docs/plan-shipments.md §7).

CREATE TYPE public.shipment_milestone_kind AS ENUM (
    'picked_up',
    'held_at_customs',
    'delivered',
    'delivery_withdrawn',
    'returning',
    'returned',
    'lost'
);

ALTER TYPE public.message_type ADD VALUE 'shipment_picked_up';
ALTER TYPE public.message_type ADD VALUE 'shipment_held_at_customs';
ALTER TYPE public.message_type ADD VALUE 'shipment_delivered';
ALTER TYPE public.message_type ADD VALUE 'shipment_delivery_withdrawn';
ALTER TYPE public.message_type ADD VALUE 'shipment_returning';
ALTER TYPE public.message_type ADD VALUE 'shipment_returned';
ALTER TYPE public.message_type ADD VALUE 'shipment_lost';

CREATE TABLE public.shipment_milestone (
    shipment_id uuid NOT NULL REFERENCES public.shipment (id),
    milestone public.shipment_milestone_kind NOT NULL,
    number integer NOT NULL CHECK (number >= 1),
    carrier_event_id text NOT NULL,
    reached_at timestamp with time zone NOT NULL,
    PRIMARY KEY (shipment_id, milestone, number),
    FOREIGN KEY (shipment_id, carrier_event_id)
        REFERENCES public.shipment_event (shipment_id, carrier_event_id)
);

CREATE TRIGGER shipment_milestone_append_only BEFORE DELETE OR UPDATE ON public.shipment_milestone FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
