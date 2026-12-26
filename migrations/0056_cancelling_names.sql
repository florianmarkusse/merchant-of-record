-- The names cancelling an order before pickup needs (docs/design-refunds.md §7), on
-- their own: PostgreSQL uses a new enum value only once it is committed.

ALTER TYPE public.actor_kind ADD VALUE 'buyer';
ALTER TYPE public.shipment_booking_state ADD VALUE 'cancelling';
ALTER TYPE public.shipment_booking_state ADD VALUE 'cancelled';
ALTER TYPE public.message_type ADD VALUE 'shipment_cancel_wanted';
ALTER TYPE public.message_type ADD VALUE 'shipment_cancelled';
ALTER TYPE public.message_type ADD VALUE 'shipment_cancel_refused';
ALTER TYPE public.consumer_name ADD VALUE 'carrier_cancel';
ALTER TYPE public.consumer_name ADD VALUE 'shipment_cancel_refund';
