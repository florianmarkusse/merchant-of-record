-- A journal entry is sealed once it commits: it names its number of lines, so a later
-- transaction cannot add any, balanced or not (docs/design-architecture.md §4).

ALTER TABLE public.journal_entry ADD COLUMN line_count integer;

-- The only change ever made to recorded entries: it fills the new column. No later
-- migration turns this trigger off.
ALTER TABLE public.journal_entry DISABLE TRIGGER journal_entry_append_only;

WITH entries AS (
    SELECT e.id,
           (SELECT count(*) FROM public.journal_line l WHERE l.entry_id = e.id)
             AS lines
    FROM public.journal_entry e
    ORDER BY e.id
    FOR UPDATE OF e
)
UPDATE public.journal_entry e
SET line_count = entries.lines
FROM entries
WHERE entries.id = e.id;

ALTER TABLE public.journal_entry ENABLE TRIGGER journal_entry_append_only;

ALTER TABLE public.journal_entry
    ALTER COLUMN line_count SET NOT NULL,
    ADD CONSTRAINT journal_entry_line_count_check CHECK (line_count >= 2);

CREATE OR REPLACE FUNCTION public.ledger_check_entry(checked_entry uuid) RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE
  promised int;
  present int;
  unbalanced currency;
BEGIN
  SELECT line_count INTO promised FROM journal_entry WHERE id = checked_entry;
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
END $$;
