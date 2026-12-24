-- What a person corrected in a shipment's events, and what brought a shipment
-- to a milestone, when, and in which order (docs/plan-shipments.md §7,
-- Corrections).

CREATE TYPE public.shipment_correction_action AS ENUM (
    'state',
    'disregard',
    'count_again'
);

ALTER TYPE public.shipment_milestone_kind ADD VALUE 'return_withdrawn';
ALTER TYPE public.message_type ADD VALUE 'shipment_return_withdrawn';

CREATE TABLE public.shipment_correction (
    shipment_id uuid NOT NULL REFERENCES public.shipment (id),
    number integer NOT NULL CHECK (number >= 1),
    action public.shipment_correction_action NOT NULL,
    kind public.shipment_event_kind,
    occurred_at timestamp with time zone,
    carrier_event_id text,
    stated_number integer,
    reason text NOT NULL CHECK (btrim(reason) <> ''),
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    PRIMARY KEY (shipment_id, number),
    FOREIGN KEY (shipment_id, carrier_event_id)
        REFERENCES public.shipment_event (shipment_id, carrier_event_id),
    FOREIGN KEY (shipment_id, stated_number)
        REFERENCES public.shipment_correction (shipment_id, number),
    CONSTRAINT shipment_correction_stated_check CHECK (
        (action = 'state') = (kind IS NOT NULL)
        AND (action = 'state') = (occurred_at IS NOT NULL)
        AND occurred_at <= created_at
        AND kind NOT IN ('other', 'customs_released', 'delivery_withdrawn')
    ),
    CONSTRAINT shipment_correction_target_check CHECK (
        num_nonnulls(carrier_event_id, stated_number)
            = CASE action WHEN 'state' THEN 0 ELSE 1 END
        AND stated_number < number
    )
);

CREATE TRIGGER shipment_correction_append_only BEFORE DELETE OR UPDATE ON public.shipment_correction FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- The table is made again, as its rows refuse an UPDATE. Until now a milestone
-- was dated and ordered by the event that brought it: the order pages listed.
CREATE TEMPORARY TABLE milestone_before (
    shipment_id uuid NOT NULL,
    milestone public.shipment_milestone_kind NOT NULL,
    number integer NOT NULL,
    carrier_event_id text NOT NULL,
    reached_at timestamp with time zone NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    place integer NOT NULL,
    PRIMARY KEY (shipment_id, milestone, number)
);

INSERT INTO milestone_before
  (shipment_id, milestone, number, carrier_event_id, reached_at, occurred_at, place)
SELECT m.shipment_id, m.milestone, m.number, m.carrier_event_id, m.reached_at,
       least(e.occurred_at, e.received_at) AS occurred_at,
       (SELECT count(*)::integer
        FROM public.shipment_milestone o
        JOIN public.shipment_event f
          ON f.shipment_id = o.shipment_id AND f.carrier_event_id = o.carrier_event_id
        WHERE o.shipment_id = m.shipment_id
          AND (o.reached_at, least(f.occurred_at, f.received_at), f.occurred_at,
               f.kind, f.carrier_event_id, o.milestone <> 'delivery_withdrawn',
               o.milestone, o.number)
           <= (m.reached_at, least(e.occurred_at, e.received_at), e.occurred_at,
               e.kind, e.carrier_event_id, m.milestone <> 'delivery_withdrawn',
               m.milestone, m.number)) AS place
FROM public.shipment_milestone m
JOIN public.shipment_event e
  ON e.shipment_id = m.shipment_id AND e.carrier_event_id = m.carrier_event_id
ORDER BY m.shipment_id, m.milestone, m.number;

DROP TABLE public.shipment_milestone;

CREATE TABLE public.shipment_milestone (
    shipment_id uuid NOT NULL REFERENCES public.shipment (id),
    milestone public.shipment_milestone_kind NOT NULL,
    number integer NOT NULL CHECK (number >= 1),
    place integer NOT NULL CHECK (place >= 1),
    carrier_event_id text,
    correction_number integer,
    occurred_at timestamp with time zone NOT NULL,
    reached_at timestamp with time zone NOT NULL,
    PRIMARY KEY (shipment_id, milestone, number),
    UNIQUE (shipment_id, place),
    FOREIGN KEY (shipment_id, carrier_event_id)
        REFERENCES public.shipment_event (shipment_id, carrier_event_id),
    FOREIGN KEY (shipment_id, correction_number)
        REFERENCES public.shipment_correction (shipment_id, number),
    CONSTRAINT shipment_milestone_cause_check CHECK (
        num_nonnulls(carrier_event_id, correction_number) = 1
    )
);

INSERT INTO public.shipment_milestone
  (shipment_id, milestone, number, place, carrier_event_id, occurred_at, reached_at)
SELECT shipment_id, milestone, number, place, carrier_event_id, occurred_at, reached_at
FROM milestone_before ORDER BY shipment_id, place;

DROP TABLE milestone_before;

CREATE TRIGGER shipment_milestone_append_only BEFORE DELETE OR UPDATE ON public.shipment_milestone FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
