-- The names the payout run needs (docs/design-payouts.md §3), on their own: PostgreSQL
-- uses a new enum value only once it is committed.

ALTER TYPE public.account_kind ADD VALUE 'merchant_payout_in_transit';
ALTER TYPE public.account_kind ADD VALUE 'transfer_fee_collected';
ALTER TYPE public.aggregate_type ADD VALUE 'merchant';
ALTER TYPE public.message_type ADD VALUE 'merchant_payout_due';
ALTER TYPE public.consumer_name ADD VALUE 'merchant_payout_run';
