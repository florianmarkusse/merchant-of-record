-- Fetching a shipment's events from a carrier that does not push them: whether
-- it is polled, since when, and which poll is due (docs/plan-shipments.md §7).

ALTER TYPE public.message_type ADD VALUE 'shipment_poll_due';
ALTER TYPE public.consumer_name ADD VALUE 'shipment_tracking_start';
ALTER TYPE public.consumer_name ADD VALUE 'carrier_poll';

CREATE TYPE public.shipment_polling_state AS ENUM (
    'not_polled',
    'polling',
    'over',
    'stopped'
);

-- The defaults fill the shipments made before this, and go at once.
ALTER TABLE public.shipment
    ADD COLUMN polling_state public.shipment_polling_state NOT NULL DEFAULT 'not_polled',
    ADD COLUMN polling_since timestamp with time zone,
    ADD COLUMN poll_number integer NOT NULL DEFAULT 0 CHECK (poll_number >= 0);
ALTER TABLE public.shipment
    ALTER COLUMN polling_state DROP DEFAULT,
    ALTER COLUMN poll_number DROP DEFAULT;

-- A label booked before this has no poll coming: it goes on the staff list,
-- where a person starts it. A returned parcel has no news left.
WITH unpolled AS (
    SELECT s.id
    FROM public.shipment s
    WHERE s.booking_state = 'labelled'
      AND s.tracking_status <> 'returned'
      AND EXISTS (SELECT 1 FROM public.carrier_account a
                  WHERE a.id = s.carrier_account_id AND a.tracking_mode = 'poll')
    ORDER BY s.id
    FOR UPDATE OF s
)
UPDATE public.shipment s
SET polling_state = 'stopped', polling_since = s.updated_at
FROM unpolled u
WHERE u.id = s.id;

-- Only a label can be followed.
ALTER TABLE public.shipment ADD CONSTRAINT shipment_polling_check CHECK (
    (polling_state = 'not_polled') = (polling_since IS NULL)
    AND (polling_state = 'not_polled' OR booking_state = 'labelled')
);
