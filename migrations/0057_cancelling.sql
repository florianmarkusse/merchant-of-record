-- Cancelling an order before pickup (docs/design-refunds.md §7).

CREATE TYPE public.carrier_cancel_mode AS ENUM ('api', 'by_hand');
CREATE TYPE public.shipment_cancellation_state AS ENUM (
    'asked', 'by_hand', 'cancelled', 'too_late'
);

-- Whether the carrier's API cancels a label. Every account so far is a fake one,
-- which cancels under every guard but `none`.
ALTER TABLE public.carrier_account ADD COLUMN cancel_mode public.carrier_cancel_mode;

WITH accounts AS (
    SELECT id FROM public.carrier_account ORDER BY id FOR UPDATE
)
UPDATE public.carrier_account a
SET cancel_mode = CASE WHEN a.book_guard = 'none'
                       THEN 'by_hand'::public.carrier_cancel_mode
                       ELSE 'api'::public.carrier_cancel_mode END
FROM accounts WHERE a.id = accounts.id;

ALTER TABLE public.carrier_account
    ALTER COLUMN cancel_mode SET NOT NULL,
    ADD CONSTRAINT carrier_account_compensates_by_api
        CHECK (book_guard <> 'compensable' OR cancel_mode = 'api');

-- One per shipment, for good: a parcel the carrier has does not come back into our
-- hands. Who asked, and how it ended.
CREATE TABLE public.shipment_cancellation (
    shipment_id uuid PRIMARY KEY REFERENCES public.shipment (id),
    state public.shipment_cancellation_state NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    asked_at timestamp with time zone NOT NULL,
    ended_by_kind public.actor_kind,
    ended_by_id text,
    ended_at timestamp with time zone,
    CONSTRAINT shipment_cancellation_ended CHECK (
        num_nonnulls(ended_by_kind, ended_by_id, ended_at)
        = CASE WHEN state IN ('cancelled', 'too_late') THEN 3 ELSE 0 END
    )
);

-- A shipment that never got a label is cancelled with what kept it from one.
ALTER TABLE public.shipment
    DROP CONSTRAINT shipment_check1,
    ADD CONSTRAINT shipment_failure_only_without_a_label CHECK (
        failure IS NULL
        OR booking_state IN ('label_failed', 'deduplicating', 'cancelled')
    ),
    DROP CONSTRAINT shipment_check2,
    ADD CONSTRAINT shipment_label_has_its_numbers CHECK (
        booking_state NOT IN ('labelled', 'cancelling')
        OR (tracking_number IS NOT NULL AND export_declaration_no IS NOT NULL)
    ),
    DROP CONSTRAINT shipment_polling_check,
    ADD CONSTRAINT shipment_polling_check CHECK (
        (polling_state = 'not_polled') = (polling_since IS NULL)
        AND (polling_state = 'not_polled'
             OR booking_state IN ('labelled', 'cancelling', 'cancelled'))
    );

-- What a line cleared of a label cancelled after it was billed is held again, to go
-- back to the buyer (docs/design-carrier-invoices.md §5). What the line billed for it
-- is a case of its own then, beside the one its difference had opened.
CREATE TABLE public.carrier_invoice_clearing_undone (
    shipment_id uuid NOT NULL,
    charge_group public.carrier_charge_group NOT NULL,
    undone_at timestamp with time zone NOT NULL,
    PRIMARY KEY (shipment_id, charge_group),
    FOREIGN KEY (shipment_id, charge_group)
        REFERENCES public.carrier_invoice_clearing (shipment_id, charge_group)
);

CREATE TRIGGER carrier_invoice_clearing_undone_append_only BEFORE DELETE OR UPDATE ON public.carrier_invoice_clearing_undone FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

ALTER TABLE public.variance_case
    ADD COLUMN of_cancelled boolean NOT NULL DEFAULT false,
    DROP CONSTRAINT variance_case_line_id_charge_group_key,
    ADD CONSTRAINT variance_case_once UNIQUE (line_id, charge_group, of_cancelled);
ALTER TABLE public.variance_case ALTER COLUMN of_cancelled DROP DEFAULT;
