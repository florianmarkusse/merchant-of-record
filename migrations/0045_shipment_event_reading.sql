-- A changed rule run again over a shipment's events (docs/plan-shipments.md §7,
-- A changed rule): the run is a row beside the corrections a person made, so
-- every milestone keeps a cause, and an event it reads otherwise has a row here.
-- What was first read stays in shipment_event; the last run's reading counts.

ALTER TYPE public.shipment_correction_action ADD VALUE 'rule_run';

-- A run is about no one event. It names the actions that are, as this
-- transaction may not use the value it adds.
ALTER TABLE public.shipment_correction
    DROP CONSTRAINT shipment_correction_target_check,
    ADD CONSTRAINT shipment_correction_target_check CHECK (
        num_nonnulls(carrier_event_id, stated_number)
            = CASE WHEN action IN ('disregard', 'count_again') THEN 1 ELSE 0 END
        AND stated_number < number
    );

CREATE TABLE public.shipment_event_reading (
    shipment_id uuid NOT NULL,
    carrier_event_id text NOT NULL,
    correction_number integer NOT NULL,
    kind public.shipment_event_kind NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    PRIMARY KEY (shipment_id, carrier_event_id, correction_number),
    FOREIGN KEY (shipment_id, carrier_event_id)
        REFERENCES public.shipment_event (shipment_id, carrier_event_id),
    FOREIGN KEY (shipment_id, correction_number)
        REFERENCES public.shipment_correction (shipment_id, number)
);

CREATE TRIGGER shipment_event_reading_append_only BEFORE DELETE OR UPDATE ON public.shipment_event_reading FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
