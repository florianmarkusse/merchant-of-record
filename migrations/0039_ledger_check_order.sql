-- An entry unbalanced in several currencies names the first of them, whatever
-- order the groups are read in (docs/plan-conventions.md, 4e).
CREATE OR REPLACE FUNCTION ledger_check_entry(checked_entry uuid) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  line_count int;
  unbalanced currency;
BEGIN
  SELECT count(*) INTO line_count FROM journal_line WHERE entry_id = checked_entry;
  IF line_count < 2 THEN
    RAISE EXCEPTION 'journal entry % has % lines, needs at least 2',
      checked_entry, line_count;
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
