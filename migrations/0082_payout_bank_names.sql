-- The names a payout at our bank needs (docs/design-payouts.md §10), on their own:
-- PostgreSQL uses a new enum value only once it is committed.

ALTER TYPE public.message_type ADD VALUE 'rail_movement_named';
ALTER TYPE public.message_type ADD VALUE 'bank_showed_transfer';
ALTER TYPE public.message_type ADD VALUE 'bank_showed_conversion';
