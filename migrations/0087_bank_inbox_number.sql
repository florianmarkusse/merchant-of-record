-- Which of a bank account's pages was read last is a number taken under the cursor's
-- lock, never the order of ids or of times (docs/design-payments.md §7).

ALTER TABLE public.bank_inbox ADD COLUMN number integer;

-- Fills the new column of the pages there are, once.
ALTER TABLE public.bank_inbox DISABLE TRIGGER bank_inbox_append_only;

WITH pages AS (
    SELECT i.id,
           (SELECT count(*) FROM public.bank_inbox b
            WHERE b.bank_account_id = i.bank_account_id
              AND (b.received_at, b.id) <= (i.received_at, i.id)) AS number
    FROM public.bank_inbox i
    ORDER BY i.id
    FOR UPDATE OF i
)
UPDATE public.bank_inbox i SET number = pages.number
FROM pages WHERE pages.id = i.id;

ALTER TABLE public.bank_inbox ENABLE TRIGGER bank_inbox_append_only;

ALTER TABLE public.bank_inbox
    ALTER COLUMN number SET NOT NULL,
    ADD CONSTRAINT bank_inbox_number_check CHECK (number >= 1),
    ADD CONSTRAINT bank_inbox_bank_account_id_number_key UNIQUE (bank_account_id, number);
