-- What a PSP promises about an answer to a dispute sent twice, and its settlement
-- lines (docs/design-disputes.md §3, §4). Every account so far is a fake one, which
-- keeps keys for all its operations or for none.

ALTER TYPE public.settlement_line_type ADD VALUE 'dispute';
ALTER TYPE public.settlement_line_type ADD VALUE 'dispute_returned';

ALTER TABLE psp_account ADD COLUMN evidence_guard duplicate_guard;

WITH accounts AS (
    SELECT id FROM psp_account ORDER BY id FOR UPDATE
)
UPDATE psp_account a SET evidence_guard = a.refund_guard
FROM accounts WHERE a.id = accounts.id;

ALTER TABLE psp_account
    ALTER COLUMN evidence_guard SET NOT NULL,
    ADD CONSTRAINT psp_account_evidence_guard_check
        CHECK (evidence_guard <> 'compensable');
