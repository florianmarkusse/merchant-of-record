-- The names a parcel the carrier destroyed needs (docs/design-refunds.md §8), on
-- their own: PostgreSQL uses a new enum value only once it is committed.

ALTER TYPE public.shipment_event_kind ADD VALUE 'destroyed';
ALTER TYPE public.shipment_tracking_status ADD VALUE 'destroyed';
ALTER TYPE public.shipment_milestone_kind ADD VALUE 'destroyed';
ALTER TYPE public.message_type ADD VALUE 'shipment_destroyed';
