-- How long a buyer may return an order: per place in market data, fixed on the
-- quote it was bought on, and when it ends on the shipment
-- (docs/plan-shipments.md §7).

CREATE TABLE public.return_window (
    load_id uuid NOT NULL REFERENCES public.market_load (id),
    line_no integer NOT NULL,
    country_iso2 character(2),
    group_code text,
    days integer NOT NULL CHECK (days >= 1),
    effective_from date NOT NULL,
    standing public.row_standing NOT NULL,
    source text NOT NULL,
    PRIMARY KEY (load_id, line_no),
    FOREIGN KEY (load_id, country_iso2) REFERENCES public.market_country (load_id, iso2),
    FOREIGN KEY (load_id, group_code) REFERENCES public.market_group (load_id, code),
    CHECK (country_iso2 IS NULL OR group_code IS NULL)
);

CREATE TRIGGER return_window_append_only BEFORE DELETE OR UPDATE ON public.return_window FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

-- Quotes made before this had no window: they get the placeholder's 14 days.
-- `USING` fills them in, as the table refuses an UPDATE.
ALTER TABLE public.quote ADD COLUMN return_window_days integer CHECK (return_window_days >= 1);
ALTER TABLE public.quote ALTER COLUMN return_window_days TYPE integer
    USING (CASE WHEN state = 'made'::public.quote_state THEN 14 END);
ALTER TABLE public.quote ADD CONSTRAINT quote_return_window_check
    CHECK ((state = 'made'::public.quote_state) = (return_window_days IS NOT NULL));

ALTER TABLE public.shipment ADD COLUMN return_window_ends_at timestamp with time zone;

-- Parcels delivered already: the 14 days and the one that covers the last
-- calendar day, from the latest delivery. It stands, or the status would not
-- say so.
WITH delivered AS (
    SELECT s.id,
           (SELECT max(least(e.occurred_at, e.received_at))
            FROM public.shipment_event e
            WHERE e.shipment_id = s.id AND e.kind = 'delivered') AS delivered_at
    FROM public.shipment s
    WHERE s.tracking_status = 'delivered'
    ORDER BY s.id
    FOR UPDATE OF s
)
UPDATE public.shipment s
SET return_window_ends_at = d.delivered_at + interval '360 hours'
FROM delivered d
WHERE d.id = s.id;

-- A returned parcel may have been delivered first; nothing else has a window.
ALTER TABLE public.shipment ADD CONSTRAINT shipment_return_window_check CHECK (
    CASE tracking_status
        WHEN 'delivered' THEN return_window_ends_at IS NOT NULL
        WHEN 'returned' THEN true
        ELSE return_window_ends_at IS NULL
    END
);
