-- The names the payout rail needs (docs/design-payouts.md §6), on their own: PostgreSQL
-- uses a new enum value only once it is committed.

ALTER TYPE public.payout_state ADD VALUE 'instructed';
ALTER TYPE public.payout_state ADD VALUE 'paid';
ALTER TYPE public.payout_state ADD VALUE 'failed';
ALTER TYPE public.payout_state ADD VALUE 'returned';
ALTER TYPE public.payout_state ADD VALUE 'withdrawn';
ALTER TYPE public.aggregate_type ADD VALUE 'rail_account';
ALTER TYPE public.aggregate_type ADD VALUE 'merchant_payout';
ALTER TYPE public.message_type ADD VALUE 'merchant_payout_withdrawn';
ALTER TYPE public.message_type ADD VALUE 'merchant_payout_paid';
ALTER TYPE public.message_type ADD VALUE 'merchant_payout_failed';
ALTER TYPE public.message_type ADD VALUE 'merchant_payout_returned';
ALTER TYPE public.message_type ADD VALUE 'payout_instruction_made';
ALTER TYPE public.message_type ADD VALUE 'payout_instruction_doubted';
ALTER TYPE public.message_type ADD VALUE 'payout_poll_due';
ALTER TYPE public.message_type ADD VALUE 'rail_inbox_stored';
ALTER TYPE public.message_type ADD VALUE 'rail_event_received';
ALTER TYPE public.consumer_name ADD VALUE 'rail_transfer_create';
ALTER TYPE public.consumer_name ADD VALUE 'rail_transfer_poll';
ALTER TYPE public.consumer_name ADD VALUE 'rail_inbox_decode';
ALTER TYPE public.consumer_name ADD VALUE 'rail_event_apply';
