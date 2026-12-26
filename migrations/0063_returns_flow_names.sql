-- The names a return needs (docs/design-refunds.md §8), on their own: PostgreSQL uses a
-- new enum value only once it is committed.

ALTER TYPE public.aggregate_type ADD VALUE 'return_request';
ALTER TYPE public.message_type ADD VALUE 'return_requested';
ALTER TYPE public.message_type ADD VALUE 'return_approved';
ALTER TYPE public.message_type ADD VALUE 'return_rejected';
ALTER TYPE public.message_type ADD VALUE 'return_sent';
ALTER TYPE public.message_type ADD VALUE 'return_refund_due';
ALTER TYPE public.message_type ADD VALUE 'return_close_due';
ALTER TYPE public.message_type ADD VALUE 'return_closed';
ALTER TYPE public.message_type ADD VALUE 'return_reopened';
ALTER TYPE public.consumer_name ADD VALUE 'return_label_create';
ALTER TYPE public.consumer_name ADD VALUE 'return_refund';
ALTER TYPE public.consumer_name ADD VALUE 'return_send_by';
ALTER TYPE public.consumer_name ADD VALUE 'return_close';
ALTER TYPE public.variance_cause ADD VALUE 'return_label';
