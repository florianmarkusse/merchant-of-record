-- Goods a buyer sends back, or keeps (docs/design-refunds.md §8).

CREATE TYPE public.return_state AS ENUM ('requested', 'approved', 'rejected', 'closed');

-- Only our decisions. Whether it has a label, is on its way or was received is read
-- from its shipment, and whether the buyer has the money from its refund.
CREATE TABLE public.return_request (
    id uuid PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES public.order_ (id),
    number integer NOT NULL CHECK (number >= 1),
    reason public.refund_reason NOT NULL,
    explanation text NOT NULL,
    state public.return_state NOT NULL,
    market_load_id uuid NOT NULL REFERENCES public.market_load (id),
    choice_id uuid REFERENCES public.merchant_return_choice (id),
    goes_back boolean NOT NULL,
    answer_due_at timestamp with time zone,
    closes_at timestamp with time zone,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    requested_at timestamp with time zone NOT NULL,
    decided_by_kind public.actor_kind,
    decided_by_id text,
    decided_at timestamp with time zone,
    rejected_because text CHECK (rejected_because <> ''),
    UNIQUE (order_id, number),
    CONSTRAINT return_request_reason CHECK (
        reason IN ('withdrawal', 'defective', 'not_as_described')
    ),
    CONSTRAINT return_request_claim_is_explained CHECK (
        reason = 'withdrawal' OR explanation <> ''
    ),
    CONSTRAINT return_request_claim_is_answered CHECK (
        (reason = 'withdrawal') = (answer_due_at IS NULL)
        AND (reason <> 'withdrawal' OR state <> 'requested')
    ),
    CONSTRAINT return_request_goes_to_an_address CHECK (
        NOT goes_back OR choice_id IS NOT NULL
    ),
    CONSTRAINT return_request_decided CHECK (
        num_nonnulls(decided_by_kind, decided_by_id, decided_at)
        = CASE state WHEN 'requested' THEN 0 ELSE 3 END
    ),
    CONSTRAINT return_request_rejected CHECK (
        (state = 'rejected') = (rejected_because IS NOT NULL)
    ),
    CONSTRAINT return_request_closes CHECK (
        CASE state
            WHEN 'closed' THEN closes_at IS NOT NULL
            WHEN 'approved' THEN goes_back OR closes_at IS NULL
            ELSE closes_at IS NULL
        END
    )
);

COMMENT ON COLUMN public.return_request.market_load_id IS 'The market data that said whether a service carries it back, and which';
COMMENT ON COLUMN public.return_request.choice_id IS 'The merchant''s choice in force when the buyer asked; empty when it had set none';
COMMENT ON COLUMN public.return_request.closes_at IS 'The last moment to send it, from its label on';

CREATE TABLE public.return_line (
    return_id uuid NOT NULL REFERENCES public.return_request (id),
    line_no integer NOT NULL CHECK (line_no >= 0),
    quantity integer NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (return_id, line_no)
);

CREATE TRIGGER return_line_append_only BEFORE DELETE OR UPDATE ON public.return_line FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- A return's parcel goes from the buyer's address to the one the merchant chose, and
-- its delivery opens no return window.
ALTER TABLE public.shipment
    ADD COLUMN return_id uuid UNIQUE REFERENCES public.return_request (id),
    ADD COLUMN shipper_address_id uuid REFERENCES public.checkout_address (id),
    ADD COLUMN receiver_choice_id uuid REFERENCES public.merchant_return_choice (id),
    ALTER COLUMN ship_from_id DROP NOT NULL,
    ALTER COLUMN receiver_address_id DROP NOT NULL,
    ADD CONSTRAINT shipment_route CHECK (
        CASE WHEN return_id IS NULL
            THEN num_nonnulls(ship_from_id, receiver_address_id) = 2
                 AND num_nonnulls(shipper_address_id, receiver_choice_id) = 0
            ELSE num_nonnulls(ship_from_id, receiver_address_id) = 0
                 AND num_nonnulls(shipper_address_id, receiver_choice_id) = 2
        END
    ),
    ADD CONSTRAINT shipment_outbound_is_first CHECK ((sequence = 0) = (return_id IS NULL)),
    DROP CONSTRAINT shipment_return_window_check,
    ADD CONSTRAINT shipment_return_window_check CHECK (
        CASE
            WHEN return_id IS NOT NULL THEN return_window_ends_at IS NULL
            WHEN tracking_status = 'delivered' THEN return_window_ends_at IS NOT NULL
            WHEN tracking_status IN ('returned', 'destroyed') THEN true
            ELSE return_window_ends_at IS NULL
        END
    );

ALTER TABLE public.refund
    ADD COLUMN return_id uuid UNIQUE REFERENCES public.return_request (id),
    ADD CONSTRAINT refund_of_return_has_an_order CHECK (
        return_id IS NULL OR order_id IS NOT NULL
    );

-- The bill of a return's label is the merchant's to bear.
ALTER TABLE public.variance_decision
    DROP CONSTRAINT variance_decision_merchants_cause,
    ADD CONSTRAINT variance_decision_merchants_cause CHECK (
        bearer = 'ours'
        OR cause IN ('merchant_weight', 'merchant_dimensions', 'merchant_hs_code',
                     'merchant_description', 'merchant_address', 'return_label')
    );
ALTER TABLE public.carrier_invoice_line_taken
    DROP CONSTRAINT carrier_invoice_line_taken_cause,
    ADD CONSTRAINT carrier_invoice_line_taken_cause CHECK (
        cause NOT IN ('merchant_weight', 'merchant_dimensions', 'merchant_hs_code',
                      'merchant_description', 'merchant_address', 'return_label')
    );
