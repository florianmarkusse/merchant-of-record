-- The names converting needs (docs/design-payouts.md §7), on their own: PostgreSQL uses
-- a new enum value only once it is committed.

ALTER TYPE public.payout_state ADD VALUE 'funding';
ALTER TYPE public.account_kind ADD VALUE 'funds_in_transit';
ALTER TYPE public.account_kind ADD VALUE 'fx_variance';
ALTER TYPE public.message_type ADD VALUE 'merchant_payout_approved';
ALTER TYPE public.message_type ADD VALUE 'payout_funding_due';
ALTER TYPE public.message_type ADD VALUE 'payout_conversion_wanted';
ALTER TYPE public.message_type ADD VALUE 'payout_conversion_doubted';
ALTER TYPE public.message_type ADD VALUE 'payout_conversion_poll_due';
ALTER TYPE public.message_type ADD VALUE 'payout_conversion_ended';
ALTER TYPE public.consumer_name ADD VALUE 'payout_fund';
ALTER TYPE public.consumer_name ADD VALUE 'rail_convert';
