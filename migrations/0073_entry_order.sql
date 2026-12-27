-- An entry that changes what we owe a merchant names the order it is for, so that a
-- payout can tell what of a balance belongs to orders not safe to pay yet
-- (docs/design-payouts.md §2).

ALTER TABLE public.journal_entry
    ADD COLUMN order_id uuid REFERENCES public.order_ (id);

-- Fills the new column of the entries there are, once. No later migration turns this
-- trigger off.
ALTER TABLE public.journal_entry DISABLE TRIGGER journal_entry_append_only;

WITH keys AS (
    SELECT 'capture:' || o.attempt_id AS key, o.id AS order_id
    FROM public.order_ o
    UNION ALL
    SELECT 'cancelled:' || o.id, o.id
    FROM public.order_ o
    UNION ALL
    SELECT 'refund:' || r.id, r.order_id
    FROM public.refund r
    UNION ALL
    SELECT 'dispute-decision:' || d.dispute_id || ':' || d.number || s.suffix, o.id
    FROM public.dispute_decision d
    JOIN public.dispute p ON p.id = d.dispute_id
    JOIN public.order_ o ON o.attempt_id = p.attempt_id
    CROSS JOIN (VALUES (''), (':reversed')) AS s (suffix)
    UNION ALL
    SELECT 'variance:' || d.case_id || ':' || d.number || s.suffix, h.order_id
    FROM public.variance_decision d
    JOIN public.variance_case c ON c.id = d.case_id
    JOIN public.shipment h ON h.id = c.shipment_id
    CROSS JOIN (VALUES (''), (':reversed')) AS s (suffix)
), named AS (
    SELECT e.id,
           (SELECT k.order_id FROM keys k WHERE k.key = e.idempotency_key) AS order_id
    FROM public.journal_entry e
    ORDER BY e.id
    FOR UPDATE OF e
)
UPDATE public.journal_entry e
SET order_id = named.order_id
FROM named
WHERE named.id = e.id AND named.order_id IS NOT NULL;

ALTER TABLE public.journal_entry ENABLE TRIGGER journal_entry_append_only;

DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM public.journal_line l
    JOIN public.journal_entry e ON e.id = l.entry_id
    WHERE l.account_kind = 'merchant_payable' AND e.order_id IS NULL
  ) THEN
    RAISE EXCEPTION 'an entry on a merchant''s balance names no order';
  END IF;
END $$;

CREATE INDEX journal_entry_by_order ON public.journal_entry (order_id)
    WHERE order_id IS NOT NULL;

CREATE OR REPLACE FUNCTION public.ledger_check_entry(checked_entry uuid) RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE
  promised int;
  present int;
  unbalanced currency;
  named_order uuid;
BEGIN
  SELECT line_count, order_id INTO promised, named_order
  FROM journal_entry WHERE id = checked_entry;
  SELECT count(*) INTO present FROM journal_line WHERE entry_id = checked_entry;
  IF present <> promised THEN
    RAISE EXCEPTION 'journal entry % has % lines, not %',
      checked_entry, present, promised;
  END IF;
  SELECT currency INTO unbalanced
  FROM journal_line
  WHERE entry_id = checked_entry
  GROUP BY currency
  HAVING sum(amount_minor) <> 0
  ORDER BY currency
  LIMIT 1;
  IF FOUND THEN
    RAISE EXCEPTION 'journal entry % does not balance in %', checked_entry, unbalanced;
  END IF;
  IF named_order IS NULL AND EXISTS (
    SELECT 1 FROM journal_line
    WHERE entry_id = checked_entry AND account_kind = 'merchant_payable'
  ) THEN
    RAISE EXCEPTION 'journal entry % is on a merchant''s balance and names no order',
      checked_entry;
  END IF;
END $$;
