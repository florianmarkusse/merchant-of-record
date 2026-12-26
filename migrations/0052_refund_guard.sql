-- What a PSP promises about a refund sent twice (docs/design-refunds.md §3). Every
-- account so far is a fake one, which keeps keys for all its operations or for none.

ALTER TABLE psp_account ADD COLUMN refund_guard duplicate_guard;

WITH accounts AS (
    SELECT id FROM psp_account ORDER BY id FOR UPDATE
)
UPDATE psp_account a SET refund_guard = a.capture_guard
FROM accounts WHERE a.id = accounts.id;

ALTER TABLE psp_account
    ALTER COLUMN refund_guard SET NOT NULL,
    ADD CONSTRAINT psp_account_refund_guard_check
        CHECK (refund_guard <> 'compensable');
