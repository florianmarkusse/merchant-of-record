-- The conversion fee a buyer pays has an account of its own: it is passed on, never
-- our margin (docs/design-payments.md §5). It was 0% until now, so no entry holds one.

ALTER TYPE public.account_kind ADD VALUE 'fx_fee_collected';
