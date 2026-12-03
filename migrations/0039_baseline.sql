-- Squashed baseline schema for public.
-- Equivalent to the replaced migration chain on an empty database.

CREATE TYPE public.account_kind AS ENUM (
    'psp_clearing',
    'tax_payable',
    'duties_payable',
    'shipping_payable',
    'merchant_payable',
    'psp_fee_collected',
    'psp_fee_variance',
    'revenue_mor_margin',
    'carrier_payable',
    'carrier_variance',
    'reserve',
    'rounding',
    'fx_position',
    'payout_in_transit',
    'bank',
    'bank_suspense'
);

CREATE TYPE public.actor_kind AS ENUM (
    'system',
    'staff',
    'merchant_api_key'
);

CREATE TYPE public.after_payment AS ENUM (
    'our_page',
    'merchant_page'
);

CREATE TYPE public.aggregate_type AS ENUM (
    'probe',
    'echo_job',
    'echo_account',
    'duty_lookup',
    'shipping_price_lookup',
    'checkout_session',
    'payment_attempt',
    'psp_account',
    'order',
    'settlement_line',
    'settlement_payout',
    'bank_account',
    'shipment',
    'carrier_account'
);

CREATE TYPE public.api_key_env AS ENUM (
    'dev',
    'test',
    'live'
);

CREATE TYPE public.api_key_state AS ENUM (
    'active',
    'revoked'
);

CREATE TYPE public.bank_provider AS ENUM (
    'fake'
);

CREATE TYPE public.card_fuel AS ENUM (
    'extra',
    'included',
    'unknown'
);

CREATE TYPE public.carrier_operation AS ENUM (
    'book',
    'cancel'
);

CREATE TYPE public.carrier_price_part AS ENUM (
    'freight',
    'fuel',
    'surcharge'
);

CREATE TYPE public.carrier_provider AS ENUM (
    'fake'
);

CREATE TYPE public.carrier_tracking_mode AS ENUM (
    'push_fat',
    'push_thin',
    'poll'
);

CREATE TYPE public.checkout_session_state AS ENUM (
    'open',
    'expired',
    'canceled',
    'quoting',
    'quoted',
    'refused',
    'paying',
    'completed'
);

CREATE TYPE public.consumer_name AS ENUM (
    'probe_echo',
    'probe_finish',
    'echo_send',
    'echo_inbox_decode',
    'echo_event_apply',
    'echo_tracking_start',
    'echo_poll',
    'echo_report_fetch',
    'duty_rate_ask',
    'shipping_price_ask',
    'quote_wait_notify',
    'quote_build',
    'checkout_session_expire',
    'psp_payment_create',
    'psp_payment_capture',
    'psp_payment_cancel',
    'psp_payment_poll',
    'psp_payment_fetch',
    'psp_inbox_decode',
    'payment_event_apply',
    'order_create',
    'session_payment_ended',
    'invoice_issue',
    'psp_settlement_fetch',
    'settlement_line_book',
    'settlement_payout_book',
    'settlement_payout_reconcile',
    'bank_statement_fetch',
    'bank_inbox_decode',
    'bank_entry_match',
    'shipment_create',
    'carrier_book',
    'carrier_inbox_decode',
    'carrier_event_match'
);

CREATE TYPE public.currency AS ENUM (
    'VND',
    'IDR',
    'SGD',
    'MYR',
    'THB',
    'PHP',
    'USD',
    'EUR',
    'GBP',
    'AUD',
    'NZD',
    'CAD',
    'CHF',
    'JPY',
    'KRW'
);

CREATE TYPE public.duplicate_guard AS ENUM (
    'vendor_constraint',
    'compensable',
    'none'
);

CREATE TYPE public.duties_paid AS ENUM (
    'yes',
    'mandatory',
    'ioss_only',
    'on_request',
    'no',
    'unknown'
);

CREATE TYPE public.duty_lookup_state AS ENUM (
    'requested',
    'answered',
    'unknown_code',
    'needs_person'
);

CREATE TYPE public.duty_mode AS ENUM (
    'vendor',
    'own_first',
    'own_only'
);

CREATE TYPE public.duty_provider AS ENUM (
    'fake'
);

CREATE TYPE public.echo_event_kind AS ENUM (
    'confirmed',
    'archived'
);

CREATE TYPE public.echo_event_mode AS ENUM (
    'push',
    'push_thin',
    'poll',
    'file',
    'none'
);

CREATE TYPE public.echo_event_source AS ENUM (
    'vendor',
    'manual'
);

CREATE TYPE public.echo_job_state AS ENUM (
    'requested',
    'deduplicating',
    'echoed',
    'refused',
    'needs_person'
);

CREATE TYPE public.echo_operation AS ENUM (
    'send',
    'cancel'
);

CREATE TYPE public.echo_provider AS ENUM (
    'fake_keyed',
    'fake_cancellable',
    'fake_plain'
);

CREATE TYPE public.echo_vendor_status AS ENUM (
    'none',
    'confirmed',
    'archived'
);

CREATE TYPE public.fee_component AS ENUM (
    'psp_fee',
    'fx',
    'mor_margin'
);

CREATE TYPE public.fuel_applies AS ENUM (
    'yes',
    'no',
    'unknown'
);

CREATE TYPE public.incoterm AS ENUM (
    'ddp',
    'dap'
);

CREATE TYPE public.invoice_section AS ENUM (
    'goods',
    'shipping',
    'tax',
    'border'
);

CREATE TYPE public.landed_band AS ENUM (
    'always',
    'up_to',
    'above'
);

CREATE TYPE public.landed_base AS ENUM (
    'goods',
    'goods_plus_freight',
    'goods_freight_duty'
);

CREATE TYPE public.landed_basis AS ENUM (
    'percent',
    'per_line',
    'per_parcel'
);

CREATE TYPE public.landed_charge AS ENUM (
    'duty',
    'additional_duty',
    'fee',
    'import_tax',
    'other_tax'
);

CREATE TYPE public.landed_collector AS ENUM (
    'border',
    'seller'
);

CREATE TYPE public.landed_limit_basis AS ENUM (
    'goods',
    'goods_plus_freight'
);

CREATE TYPE public.market_group_kind AS ENUM (
    'legal',
    'region'
);

CREATE TYPE public.market_status AS ENUM (
    'open',
    'conditional',
    'closed',
    'undecided',
    'not_assessed'
);

CREATE TYPE public.merchant_kyb_state AS ENUM (
    'pending',
    'approved',
    'suspended'
);

CREATE TYPE public.message_type AS ENUM (
    'probe_started',
    'probe_echoed',
    'echo_job_requested',
    'echo_job_echoed',
    'echo_job_refused',
    'echo_job_needs_person',
    'echo_inbox_stored',
    'echo_vendor_event_received',
    'echo_job_confirmed',
    'echo_job_archived',
    'echo_poll_due',
    'echo_events_wanted',
    'echo_report_due',
    'duty_rate_needed',
    'duty_rate_found',
    'duty_rate_unknown_code',
    'duty_rate_needs_person',
    'duty_rate_disagreed',
    'shipping_price_needed',
    'shipping_price_found',
    'shipping_price_not_served',
    'shipping_price_needs_person',
    'checkout_session_created',
    'quote_requested',
    'quote_made',
    'quote_refused',
    'quote_inputs_arrived',
    'checkout_session_expiry_due',
    'checkout_session_expired',
    'payment_attempt_created',
    'payment_action_required',
    'payment_authorised',
    'payment_captured',
    'payment_declined',
    'payment_expired',
    'payment_cancelled',
    'payment_needs_person',
    'payment_cancel_wanted',
    'payment_poll_due',
    'payment_events_wanted',
    'psp_inbox_stored',
    'psp_event_received',
    'checkout_session_completed',
    'order_paid',
    'invoice_issued',
    'psp_settlement_due',
    'settlement_line_received',
    'settlement_payout_reported',
    'bank_statement_due',
    'bank_inbox_stored',
    'bank_entry_received',
    'shipment_created',
    'shipment_label_booked',
    'shipment_label_failed',
    'shipment_needs_person',
    'shipment_booking_retried',
    'carrier_inbox_stored',
    'carrier_event_received',
    'carrier_event_unmatched',
    'shipment_events_wanted'
);

CREATE TYPE public.not_offered_reason AS ENUM (
    'service_not_confirmed',
    'card_not_in_force',
    'card_not_confirmed',
    'no_zone',
    'zone_not_confirmed',
    'over_weight',
    'price_range',
    'category_restricted',
    'surcharge_not_confirmed',
    'fuel_unknown',
    'not_duty_paid',
    'fx_missing',
    'carrier_not_served',
    'carrier_needs_person',
    'placeholder'
);

CREATE TYPE public.order_state AS ENUM (
    'paid'
);

CREATE TYPE public.payment_action_kind AS ENUM (
    'redirect',
    'qr'
);

CREATE TYPE public.payment_attempt_state AS ENUM (
    'requested',
    'action_required',
    'authorised',
    'cancelling',
    'captured',
    'declined',
    'expired',
    'cancelled',
    'needs_person'
);

CREATE TYPE public.payment_method AS ENUM (
    'card',
    'qr'
);

CREATE TYPE public.preference_condition AS ENUM (
    'origin_statement',
    'certificate_of_origin',
    'exporter_registration',
    'direct_shipment',
    'not_under_ioss'
);

CREATE TYPE public.price_expiry AS ENUM (
    'carrier_first',
    'own_period'
);

CREATE TYPE public.price_source AS ENUM (
    'own_table',
    'carrier_api'
);

CREATE TYPE public.probe_state AS ENUM (
    'started',
    'echoed',
    'finished'
);

CREATE TYPE public.provider_account_kind AS ENUM (
    'fake',
    'sandbox',
    'live'
);

CREATE TYPE public.psp_capture_mode AS ENUM (
    'sale',
    'authorise_capture'
);

CREATE TYPE public.psp_event_kind AS ENUM (
    'authorised',
    'captured',
    'declined',
    'expired',
    'cancelled'
);

CREATE TYPE public.psp_inbound_mode AS ENUM (
    'push_fat',
    'push_thin',
    'poll',
    'settlement_file',
    'settlement_page',
    'settlement_payout'
);

CREATE TYPE public.psp_operation AS ENUM (
    'create',
    'capture',
    'cancel'
);

CREATE TYPE public.psp_provider AS ENUM (
    'fake'
);

CREATE TYPE public.psp_settlement_mode AS ENUM (
    'file',
    'api'
);

CREATE TYPE public.psp_settlement_read_phase AS ENUM (
    'payout',
    'lines'
);

CREATE TYPE public.psp_status_mode AS ENUM (
    'push_fat',
    'push_thin',
    'poll'
);

CREATE TYPE public.quote_part_kind AS ENUM (
    'goods',
    'psp_fee',
    'fx',
    'mor_margin',
    'freight',
    'surcharge',
    'fuel',
    'duty_paid_fee',
    'duty',
    'additional_duty',
    'customs_fee',
    'import_tax',
    'other_tax'
);

CREATE TYPE public.quote_state AS ENUM (
    'made',
    'refused'
);

CREATE TYPE public.research_status AS ENUM (
    'verified',
    'secondary',
    'estimate',
    'unverified',
    'to_fetch',
    'awaiting_answer',
    'n/a'
);

CREATE TYPE public.restriction_rule AS ENUM (
    'allowed',
    'restricted',
    'prohibited',
    'unknown'
);

CREATE TYPE public.rounding_mode AS ENUM (
    'half_even',
    'half_away_from_zero',
    'toward_zero',
    'away_from_zero',
    'floor',
    'ceiling'
);

CREATE TYPE public.row_standing AS ENUM (
    'placeholder',
    'agreed'
);

CREATE TYPE public.service_tier AS ENUM (
    'express',
    'day_definite',
    'economy',
    'postal'
);

CREATE TYPE public.settlement_exception_kind AS ENUM (
    'unknown_reference',
    'not_captured',
    'amount_differs',
    'currency_differs',
    'settled_twice',
    'unknown_type'
);

CREATE TYPE public.settlement_line_state AS ENUM (
    'received',
    'waiting',
    'booked',
    'exception',
    'counted'
);

CREATE TYPE public.settlement_line_type AS ENUM (
    'capture',
    'unknown',
    'balance_transfer'
);

CREATE TYPE public.settlement_reconciliation AS ENUM (
    'open',
    'balanced'
);

CREATE TYPE public.shipment_booking_state AS ENUM (
    'booking',
    'labelled',
    'deduplicating',
    'label_failed',
    'needs_person'
);

CREATE TYPE public.shipment_document_kind AS ENUM (
    'label',
    'commercial_invoice'
);

CREATE TYPE public.shipment_failure AS ENUM (
    'ship_from_elsewhere',
    'no_carrier_account',
    'address_refused',
    'customs_refused',
    'refused'
);

CREATE TYPE public.shipment_tracking_status AS ENUM (
    'none',
    'picked_up',
    'in_transit',
    'held_at_customs',
    'delivered',
    'returning',
    'returned',
    'lost'
);

CREATE TYPE public.shipping_price_state AS ENUM (
    'requested',
    'answered',
    'not_served',
    'needs_person'
);

CREATE TYPE public.surcharge_basis AS ENUM (
    'percent_of_freight',
    'percent_of_duties',
    'percent_of_value',
    'per_shipment',
    'per_piece',
    'per_kg',
    'per_line'
);

CREATE TYPE public.surcharge_trigger AS ENUM (
    'always',
    'duties_paid',
    'passthrough',
    'optional',
    'on_event'
);

CREATE TYPE public.vendor_request_state AS ENUM (
    'sent',
    'succeeded',
    'refused',
    'not_sent'
);

CREATE TABLE public.api_idempotency (
    merchant_id uuid NOT NULL,
    key text NOT NULL,
    request_sha256 bytea NOT NULL,
    status integer,
    response bytea,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT api_idempotency_check CHECK (((status IS NULL) = (response IS NULL))),
    CONSTRAINT api_idempotency_key_check CHECK (((key <> ''::text) AND (length(key) <= 255))),
    CONSTRAINT api_idempotency_request_sha256_check CHECK ((length(request_sha256) = 32))
);

CREATE TABLE public.api_key (
    id text NOT NULL,
    merchant_id uuid NOT NULL,
    env public.api_key_env NOT NULL,
    secret_sha256 bytea NOT NULL,
    state public.api_key_state NOT NULL,
    created_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    CONSTRAINT api_key_check CHECK (((state = 'revoked'::public.api_key_state) = (revoked_at IS NOT NULL))),
    CONSTRAINT api_key_secret_sha256_check CHECK ((length(secret_sha256) = 32))
);

CREATE TABLE public.bank_account (
    id uuid NOT NULL,
    name text NOT NULL,
    provider public.bank_provider NOT NULL,
    kind public.provider_account_kind NOT NULL,
    base_url text NOT NULL,
    timeout_ms integer NOT NULL,
    credentials_ref text,
    external_ref text NOT NULL,
    currency public.currency NOT NULL,
    statement_interval_s integer NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT bank_account_check CHECK (((kind = 'fake'::public.provider_account_kind) = (credentials_ref IS NULL))),
    CONSTRAINT bank_account_statement_interval_s_check CHECK ((statement_interval_s > 0)),
    CONSTRAINT bank_account_timeout_ms_check CHECK ((timeout_ms > 0))
);

CREATE TABLE public.bank_balance_shown (
    bank_account_id uuid NOT NULL,
    inbox_id uuid NOT NULL,
    balance_minor bigint NOT NULL
);

CREATE TABLE public.bank_cursor (
    bank_account_id uuid NOT NULL,
    page_key text,
    started_at timestamp with time zone NOT NULL
);

CREATE TABLE public.bank_entry (
    id uuid NOT NULL,
    bank_account_id uuid NOT NULL,
    vendor_entry_id text NOT NULL,
    amount_minor bigint NOT NULL,
    currency public.currency NOT NULL,
    remittance text NOT NULL,
    counterparty text NOT NULL,
    booked_on date NOT NULL,
    balance_after_minor bigint NOT NULL,
    inbox_id uuid NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    CONSTRAINT bank_entry_amount_minor_check CHECK ((amount_minor <> 0))
);

CREATE TABLE public.bank_entry_note (
    entry_id uuid NOT NULL,
    note text NOT NULL,
    noted_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    CONSTRAINT bank_entry_note_note_check CHECK ((btrim(note) <> ''::text))
);

CREATE TABLE public.bank_inbox (
    id uuid NOT NULL,
    bank_account_id uuid NOT NULL,
    body_sha256 text NOT NULL,
    body bytea NOT NULL,
    received_at timestamp with time zone NOT NULL
);

CREATE TABLE public.bank_match (
    entry_id uuid NOT NULL,
    payout_id uuid NOT NULL,
    matched_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL
);

CREATE TABLE public.carrier_account (
    id uuid NOT NULL,
    carrier text NOT NULL,
    provider public.carrier_provider NOT NULL,
    base_url text NOT NULL,
    timeout_ms integer NOT NULL,
    price_valid_for_s integer NOT NULL,
    price_expiry public.price_expiry NOT NULL,
    kind public.provider_account_kind NOT NULL,
    book_guard public.duplicate_guard NOT NULL,
    tracking_mode public.carrier_tracking_mode NOT NULL,
    poll_interval_s integer NOT NULL,
    webhook_secret text NOT NULL,
    credentials_ref text,
    CONSTRAINT carrier_account_check CHECK (((provider <> 'fake'::public.carrier_provider) OR (kind = 'fake'::public.provider_account_kind))),
    CONSTRAINT carrier_account_check1 CHECK (((kind = 'fake'::public.provider_account_kind) = (credentials_ref IS NULL))),
    CONSTRAINT carrier_account_poll_interval_s_check CHECK ((poll_interval_s > 0)),
    CONSTRAINT carrier_account_price_valid_for_s_check CHECK ((price_valid_for_s > 0)),
    CONSTRAINT carrier_account_timeout_ms_check CHECK ((timeout_ms > 0))
);

CREATE TABLE public.carrier_event_unmatched (
    account_id uuid NOT NULL,
    carrier_event_id text NOT NULL,
    tracking_number text NOT NULL,
    inbox_id uuid NOT NULL,
    recorded_at timestamp with time zone NOT NULL
);

CREATE TABLE public.carrier_inbox (
    id uuid NOT NULL,
    account_id uuid NOT NULL,
    mode public.carrier_tracking_mode NOT NULL,
    body_sha256 text NOT NULL,
    body bytea NOT NULL,
    received_at timestamp with time zone NOT NULL
);

CREATE TABLE public.carrier_request (
    id uuid NOT NULL,
    shipment_id uuid NOT NULL,
    operation public.carrier_operation NOT NULL,
    number integer NOT NULL,
    idempotency_key text NOT NULL,
    state public.vendor_request_state NOT NULL,
    sends integer DEFAULT 0 NOT NULL,
    target_tracking_number text,
    result text,
    created_at timestamp with time zone NOT NULL,
    completed_at timestamp with time zone,
    CONSTRAINT carrier_request_check CHECK (((operation = 'cancel'::public.carrier_operation) = (target_tracking_number IS NOT NULL))),
    CONSTRAINT carrier_request_number_check CHECK ((number >= 1)),
    CONSTRAINT carrier_request_sends_check CHECK ((sends >= 0))
);

CREATE TABLE public.checkout_address (
    id uuid NOT NULL,
    session_id uuid NOT NULL,
    name text NOT NULL,
    email text NOT NULL,
    phone_dial_code text NOT NULL,
    phone_number text NOT NULL,
    line1 text NOT NULL,
    line2 text,
    city text NOT NULL,
    region text,
    postcode text,
    country character(2) NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT checkout_address_city_check CHECK ((city <> ''::text)),
    CONSTRAINT checkout_address_email_check CHECK ((email <> ''::text)),
    CONSTRAINT checkout_address_line1_check CHECK ((line1 <> ''::text)),
    CONSTRAINT checkout_address_name_check CHECK ((name <> ''::text)),
    CONSTRAINT checkout_address_phone_dial_code_check CHECK ((phone_dial_code ~ '^\+[0-9]{1,4}$'::text)),
    CONSTRAINT checkout_address_phone_number_check CHECK ((phone_number ~ '^[0-9]{4,15}$'::text))
);

CREATE TABLE public.checkout_session (
    id uuid NOT NULL,
    merchant_id uuid NOT NULL,
    state public.checkout_session_state NOT NULL,
    merchant_reference text,
    return_url text NOT NULL,
    cancel_url text NOT NULL,
    weight_g integer NOT NULL,
    length_mm integer NOT NULL,
    width_mm integer NOT NULL,
    height_mm integer NOT NULL,
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    address_id uuid,
    quote_id uuid,
    after_payment public.after_payment NOT NULL,
    CONSTRAINT checkout_session_address_for_state CHECK (((state <> ALL (ARRAY['quoting'::public.checkout_session_state, 'quoted'::public.checkout_session_state, 'refused'::public.checkout_session_state])) OR (address_id IS NOT NULL))),
    CONSTRAINT checkout_session_check CHECK ((expires_at > created_at)),
    CONSTRAINT checkout_session_height_mm_check CHECK ((height_mm > 0)),
    CONSTRAINT checkout_session_length_mm_check CHECK ((length_mm > 0)),
    CONSTRAINT checkout_session_quote_for_state CHECK (((state <> ALL (ARRAY['quoted'::public.checkout_session_state, 'refused'::public.checkout_session_state])) OR (quote_id IS NOT NULL))),
    CONSTRAINT checkout_session_weight_g_check CHECK ((weight_g > 0)),
    CONSTRAINT checkout_session_width_mm_check CHECK ((width_mm > 0))
);

CREATE TABLE public.checkout_session_line (
    session_id uuid NOT NULL,
    line_no integer NOT NULL,
    name text NOT NULL,
    quantity integer NOT NULL,
    unit_price_minor bigint NOT NULL,
    currency public.currency NOT NULL,
    category text NOT NULL,
    merchant_sku text NOT NULL,
    customs_description text NOT NULL,
    origin_country character(2) NOT NULL,
    weight_g integer NOT NULL,
    merchant_hs_code text,
    classification_id uuid NOT NULL,
    hs_code text NOT NULL,
    CONSTRAINT checkout_session_line_customs_description_check CHECK ((customs_description <> ''::text)),
    CONSTRAINT checkout_session_line_hs_code_check CHECK ((hs_code ~ '^[0-9]{6,10}$'::text)),
    CONSTRAINT checkout_session_line_line_no_check CHECK ((line_no >= 0)),
    CONSTRAINT checkout_session_line_merchant_hs_code_check CHECK ((merchant_hs_code ~ '^[0-9]{4,10}$'::text)),
    CONSTRAINT checkout_session_line_name_check CHECK ((name <> ''::text)),
    CONSTRAINT checkout_session_line_quantity_check CHECK ((quantity > 0)),
    CONSTRAINT checkout_session_line_unit_price_minor_check CHECK ((unit_price_minor >= 0)),
    CONSTRAINT checkout_session_line_weight_g_check CHECK ((weight_g > 0))
);

CREATE TABLE public.duty_answer (
    lookup_id uuid NOT NULL,
    charge public.landed_charge NOT NULL,
    formula text NOT NULL,
    rate_numerator bigint,
    rate_denominator bigint,
    note text,
    hs_code_used text NOT NULL,
    compared_load_id uuid,
    own_rate_numerator bigint,
    own_rate_denominator bigint,
    own_line_no integer,
    answered_at timestamp with time zone NOT NULL,
    CONSTRAINT duty_answer_check CHECK (((rate_numerator IS NULL) = (rate_denominator IS NULL))),
    CONSTRAINT duty_answer_check1 CHECK (((own_rate_numerator IS NULL) = (own_rate_denominator IS NULL))),
    CONSTRAINT duty_answer_check2 CHECK (((own_rate_numerator IS NULL) = (own_line_no IS NULL))),
    CONSTRAINT duty_answer_rate_denominator_check CHECK ((rate_denominator > 0)),
    CONSTRAINT duty_answer_rate_numerator_check CHECK ((rate_numerator >= 0))
);

CREATE TABLE public.duty_lookup (
    id uuid NOT NULL,
    vendor_name text NOT NULL,
    destination character(2) NOT NULL,
    origin character(2) NOT NULL,
    hs_code text NOT NULL,
    state public.duty_lookup_state NOT NULL,
    calls integer DEFAULT 0 NOT NULL,
    detail text,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT duty_lookup_calls_check CHECK ((calls >= 0)),
    CONSTRAINT duty_lookup_hs_code_check CHECK ((hs_code ~ '^[0-9]{4,10}$'::text))
);

CREATE TABLE public.duty_source (
    load_id uuid NOT NULL,
    iso2 character(2) NOT NULL,
    mode public.duty_mode NOT NULL,
    vendor_name text,
    CONSTRAINT duty_source_vendor_named CHECK (((mode = 'own_only'::public.duty_mode) = (vendor_name IS NULL)))
);

CREATE TABLE public.duty_vendor_account (
    id uuid NOT NULL,
    vendor_name text NOT NULL,
    provider public.duty_provider NOT NULL,
    base_url text NOT NULL,
    timeout_ms integer NOT NULL,
    kind public.provider_account_kind NOT NULL,
    CONSTRAINT duty_vendor_account_check CHECK (((provider <> 'fake'::public.duty_provider) OR (kind = 'fake'::public.provider_account_kind))),
    CONSTRAINT duty_vendor_account_timeout_ms_check CHECK ((timeout_ms > 0))
);

CREATE TABLE public.echo_account (
    id uuid NOT NULL,
    provider public.echo_provider NOT NULL,
    base_url text NOT NULL,
    timeout_ms integer NOT NULL,
    event_mode public.echo_event_mode DEFAULT 'none'::public.echo_event_mode NOT NULL,
    webhook_secret text DEFAULT ''::text NOT NULL,
    poll_interval_s integer DEFAULT 300 NOT NULL,
    kind public.provider_account_kind NOT NULL,
    CONSTRAINT echo_account_kind_check CHECK ((kind = 'fake'::public.provider_account_kind)),
    CONSTRAINT echo_account_poll_interval_s_check CHECK ((poll_interval_s > 0)),
    CONSTRAINT echo_account_timeout_ms_check CHECK ((timeout_ms > 0))
);

CREATE TABLE public.echo_inbox (
    id uuid NOT NULL,
    account_id uuid NOT NULL,
    mode public.echo_event_mode NOT NULL,
    body_sha256 text NOT NULL,
    body bytea NOT NULL,
    received_at timestamp with time zone NOT NULL
);

CREATE TABLE public.echo_job (
    id uuid NOT NULL,
    account_id uuid NOT NULL,
    message text NOT NULL,
    state public.echo_job_state NOT NULL,
    vendor_echo_id text,
    refusal text,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    vendor_status public.echo_vendor_status DEFAULT 'none'::public.echo_vendor_status NOT NULL
);

CREATE TABLE public.echo_job_event (
    echo_job_id uuid NOT NULL,
    vendor_event_id text NOT NULL,
    kind public.echo_event_kind NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    source public.echo_event_source NOT NULL,
    inbox_id uuid,
    recorded_at timestamp with time zone NOT NULL,
    CONSTRAINT echo_job_event_check CHECK (((source = 'vendor'::public.echo_event_source) = (inbox_id IS NOT NULL)))
);

CREATE TABLE public.echo_job_milestone (
    echo_job_id uuid NOT NULL,
    status public.echo_vendor_status NOT NULL,
    reached_at timestamp with time zone NOT NULL,
    CONSTRAINT echo_job_milestone_status_check CHECK ((status <> 'none'::public.echo_vendor_status))
);

CREATE TABLE public.echo_report_cursor (
    account_id uuid NOT NULL,
    last_report text,
    pending_report text
);

CREATE TABLE public.echo_request (
    id uuid NOT NULL,
    echo_job_id uuid NOT NULL,
    operation public.echo_operation NOT NULL,
    number integer NOT NULL,
    idempotency_key text NOT NULL,
    state public.vendor_request_state NOT NULL,
    sends integer DEFAULT 0 NOT NULL,
    target_echo_id text,
    result_echo_id text,
    refusal text,
    created_at timestamp with time zone NOT NULL,
    completed_at timestamp with time zone,
    CONSTRAINT echo_request_check CHECK (((operation = 'cancel'::public.echo_operation) = (target_echo_id IS NOT NULL))),
    CONSTRAINT echo_request_number_check CHECK ((number >= 1))
);

CREATE TABLE public.fee_rule (
    load_id uuid NOT NULL,
    line_no integer NOT NULL,
    component public.fee_component NOT NULL,
    country_iso2 character(2),
    group_code text,
    rate_numerator bigint NOT NULL,
    rate_denominator bigint NOT NULL,
    fixed_minor bigint,
    fixed_currency public.currency,
    effective_from date NOT NULL,
    standing public.row_standing NOT NULL,
    source text NOT NULL,
    CONSTRAINT fee_rule_check CHECK (((country_iso2 IS NULL) OR (group_code IS NULL))),
    CONSTRAINT fee_rule_check1 CHECK (((fixed_minor IS NULL) = (fixed_currency IS NULL))),
    CONSTRAINT fee_rule_fixed_minor_check CHECK ((fixed_minor >= 0)),
    CONSTRAINT fee_rule_rate_denominator_check CHECK ((rate_denominator > 0)),
    CONSTRAINT fee_rule_rate_numerator_check CHECK ((rate_numerator >= 0))
);

CREATE TABLE public.hs_rate (
    load_id uuid NOT NULL,
    line_no integer NOT NULL,
    country_iso2 character(2),
    group_code text,
    hs_prefix text NOT NULL,
    charge public.landed_charge NOT NULL,
    origin_iso2 character(2),
    agreement text,
    conditions public.preference_condition[] NOT NULL,
    rate_numerator bigint NOT NULL,
    rate_denominator bigint NOT NULL,
    effective_from date,
    status public.research_status NOT NULL,
    source text NOT NULL,
    source_url text NOT NULL,
    CONSTRAINT hs_rate_check CHECK (((country_iso2 IS NULL) <> (group_code IS NULL))),
    CONSTRAINT hs_rate_check1 CHECK (((agreement IS NOT NULL) OR (cardinality(conditions) = 0))),
    CONSTRAINT hs_rate_check2 CHECK (((agreement IS NULL) OR (origin_iso2 IS NOT NULL))),
    CONSTRAINT hs_rate_hs_prefix_check CHECK ((hs_prefix ~ '^[0-9]{2,10}$'::text)),
    CONSTRAINT hs_rate_rate_denominator_check CHECK ((rate_denominator > 0)),
    CONSTRAINT hs_rate_rate_numerator_check CHECK ((rate_numerator >= 0))
);

CREATE TABLE public.inbox (
    consumer public.consumer_name NOT NULL,
    message_id uuid NOT NULL,
    handled_at timestamp with time zone NOT NULL
);

CREATE TABLE public.invoice (
    id uuid NOT NULL,
    order_id uuid NOT NULL,
    series text NOT NULL,
    number bigint NOT NULL,
    number_text text NOT NULL,
    issued_at timestamp with time zone NOT NULL,
    paid_at timestamp with time zone NOT NULL,
    currency public.currency NOT NULL,
    total_minor bigint NOT NULL,
    seller_name text NOT NULL,
    seller_address text NOT NULL,
    seller_tax_label text,
    seller_tax_id text,
    merchant_legal_name text NOT NULL,
    buyer_name text NOT NULL,
    buyer_line1 text NOT NULL,
    buyer_line2 text,
    buyer_city text NOT NULL,
    buyer_region text,
    buyer_postcode text,
    buyer_country character(2) NOT NULL,
    CONSTRAINT invoice_check CHECK (((seller_tax_label IS NULL) = (seller_tax_id IS NULL))),
    CONSTRAINT invoice_number_check CHECK ((number >= 1)),
    CONSTRAINT invoice_total_minor_check CHECK ((total_minor >= 0))
);

CREATE TABLE public.invoice_line (
    invoice_id uuid NOT NULL,
    line_no integer NOT NULL,
    section public.invoice_section NOT NULL,
    description text NOT NULL,
    quantity integer,
    amount_minor bigint NOT NULL,
    rule_text text,
    source text,
    CONSTRAINT invoice_line_description_check CHECK ((description <> ''::text)),
    CONSTRAINT invoice_line_line_no_check CHECK ((line_no >= 0)),
    CONSTRAINT invoice_line_quantity_check CHECK ((quantity > 0))
);

CREATE TABLE public.invoice_series (
    code text NOT NULL,
    next_number bigint NOT NULL,
    CONSTRAINT invoice_series_code_check CHECK ((code ~ '^[A-Z][A-Z0-9-]*$'::text)),
    CONSTRAINT invoice_series_next_number_check CHECK ((next_number >= 1))
);

CREATE TABLE public.journal_entry (
    id uuid NOT NULL,
    idempotency_key text NOT NULL,
    description text NOT NULL,
    effective_at timestamp with time zone NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL
);

CREATE TABLE public.journal_line (
    entry_id uuid NOT NULL,
    line_no integer NOT NULL,
    account_kind public.account_kind NOT NULL,
    account_scope text NOT NULL,
    amount_minor bigint NOT NULL,
    currency public.currency NOT NULL,
    CONSTRAINT journal_line_amount_minor_check CHECK ((amount_minor <> 0))
);

CREATE TABLE public.landed_rate (
    load_id uuid NOT NULL,
    line_no integer NOT NULL,
    country_iso2 character(2),
    group_code text,
    category text,
    charge public.landed_charge NOT NULL,
    collector public.landed_collector NOT NULL,
    band public.landed_band NOT NULL,
    limit_minor bigint,
    limit_currency public.currency,
    limit_basis public.landed_limit_basis,
    basis public.landed_basis NOT NULL,
    rate_numerator bigint,
    rate_denominator bigint,
    amount_minor bigint,
    amount_currency public.currency,
    base public.landed_base,
    effective_from date,
    status public.research_status NOT NULL,
    source text NOT NULL,
    source_url text NOT NULL,
    CONSTRAINT landed_rate_amount_minor_check CHECK (((amount_minor IS NULL) OR (amount_minor >= 0))),
    CONSTRAINT landed_rate_check CHECK (((country_iso2 IS NULL) <> (group_code IS NULL))),
    CONSTRAINT landed_rate_check1 CHECK (((band = 'always'::public.landed_band) = (limit_minor IS NULL))),
    CONSTRAINT landed_rate_check2 CHECK (((limit_minor IS NULL) = (limit_currency IS NULL))),
    CONSTRAINT landed_rate_check3 CHECK (((limit_minor IS NULL) = (limit_basis IS NULL))),
    CONSTRAINT landed_rate_check4 CHECK (((basis = 'percent'::public.landed_basis) = (rate_numerator IS NOT NULL))),
    CONSTRAINT landed_rate_check5 CHECK (((rate_numerator IS NULL) = (rate_denominator IS NULL))),
    CONSTRAINT landed_rate_check6 CHECK (((basis = 'percent'::public.landed_basis) = (base IS NOT NULL))),
    CONSTRAINT landed_rate_check7 CHECK (((basis = 'percent'::public.landed_basis) = (amount_minor IS NULL))),
    CONSTRAINT landed_rate_check8 CHECK (((amount_minor IS NULL) = (amount_currency IS NULL))),
    CONSTRAINT landed_rate_limit_minor_check CHECK (((limit_minor IS NULL) OR (limit_minor >= 0))),
    CONSTRAINT landed_rate_rate_denominator_check CHECK (((rate_denominator IS NULL) OR (rate_denominator > 0))),
    CONSTRAINT landed_rate_rate_numerator_check CHECK (((rate_numerator IS NULL) OR (rate_numerator >= 0)))
);

CREATE TABLE public.market_category (
    load_id uuid NOT NULL,
    category text NOT NULL,
    label text NOT NULL
);

CREATE TABLE public.market_country (
    load_id uuid NOT NULL,
    iso2 character(2) NOT NULL,
    name text NOT NULL,
    currency character(3),
    status public.market_status NOT NULL,
    status_note text NOT NULL
);

CREATE TABLE public.market_fx_rate (
    load_id uuid NOT NULL,
    base_currency public.currency NOT NULL,
    quote_currency public.currency NOT NULL,
    rate_numerator bigint NOT NULL,
    rate_denominator bigint NOT NULL,
    as_of date NOT NULL,
    status public.research_status NOT NULL,
    source text NOT NULL,
    CONSTRAINT market_fx_rate_rate_denominator_check CHECK ((rate_denominator > 0)),
    CONSTRAINT market_fx_rate_rate_numerator_check CHECK ((rate_numerator > 0))
);

CREATE TABLE public.market_group (
    load_id uuid NOT NULL,
    code text NOT NULL,
    label text NOT NULL,
    kind public.market_group_kind NOT NULL
);

CREATE TABLE public.market_group_member (
    load_id uuid NOT NULL,
    group_code text NOT NULL,
    iso2 character(2) NOT NULL
);

CREATE TABLE public.market_load (
    id uuid NOT NULL,
    content_sha256 text NOT NULL,
    git_commit text NOT NULL,
    loaded_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    number integer NOT NULL,
    CONSTRAINT market_load_number_check CHECK ((number >= 1))
);

CREATE TABLE public.market_registration (
    load_id uuid NOT NULL,
    iso2 character(2) NOT NULL,
    scheme text NOT NULL,
    number text NOT NULL,
    effective_from date NOT NULL
);

CREATE TABLE public.merchant (
    id uuid NOT NULL,
    legal_name text NOT NULL,
    display_name text NOT NULL,
    country character(2) NOT NULL,
    daily_vendor_asks integer NOT NULL,
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    kyb_state public.merchant_kyb_state DEFAULT 'pending'::public.merchant_kyb_state NOT NULL,
    support_email text,
    settings_changed_at timestamp with time zone,
    settings_actor_kind public.actor_kind,
    settings_actor_id text,
    CONSTRAINT merchant_check CHECK ((((settings_changed_at IS NULL) = (settings_actor_kind IS NULL)) AND ((settings_changed_at IS NULL) = (settings_actor_id IS NULL)))),
    CONSTRAINT merchant_daily_vendor_asks_check CHECK ((daily_vendor_asks >= 0)),
    CONSTRAINT merchant_display_name_check CHECK ((display_name <> ''::text)),
    CONSTRAINT merchant_legal_name_check CHECK ((legal_name <> ''::text)),
    CONSTRAINT merchant_support_email_check CHECK ((support_email <> ''::text))
);

CREATE TABLE public.merchant_kyb_change (
    id uuid NOT NULL,
    merchant_id uuid NOT NULL,
    state public.merchant_kyb_state NOT NULL,
    changed_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL
);

CREATE TABLE public.merchant_ship_from (
    id uuid NOT NULL,
    merchant_id uuid NOT NULL,
    name text NOT NULL,
    email text NOT NULL,
    phone_dial_code text NOT NULL,
    phone_number text NOT NULL,
    line1 text NOT NULL,
    line2 text,
    city text NOT NULL,
    region text,
    postcode text,
    country character(2) NOT NULL,
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    number integer NOT NULL,
    CONSTRAINT merchant_ship_from_city_check CHECK ((city <> ''::text)),
    CONSTRAINT merchant_ship_from_email_check CHECK ((email <> ''::text)),
    CONSTRAINT merchant_ship_from_line1_check CHECK ((line1 <> ''::text)),
    CONSTRAINT merchant_ship_from_name_check CHECK ((name <> ''::text)),
    CONSTRAINT merchant_ship_from_number_check CHECK ((number >= 1)),
    CONSTRAINT merchant_ship_from_phone_dial_code_check CHECK ((phone_dial_code ~ '^\+[0-9]{1,4}$'::text)),
    CONSTRAINT merchant_ship_from_phone_number_check CHECK ((phone_number ~ '^[0-9]{4,15}$'::text))
);

CREATE TABLE public.merchant_vendor_asks (
    merchant_id uuid NOT NULL,
    day date NOT NULL,
    asks integer NOT NULL,
    CONSTRAINT merchant_vendor_asks_asks_check CHECK ((asks >= 0))
);

CREATE TABLE public.order_ (
    id uuid NOT NULL,
    session_id uuid NOT NULL,
    attempt_id uuid NOT NULL,
    merchant_id uuid NOT NULL,
    quote_id uuid NOT NULL,
    option_no integer NOT NULL,
    address_id uuid NOT NULL,
    state public.order_state NOT NULL,
    paid_at timestamp with time zone NOT NULL,
    buyer_token text NOT NULL,
    created_at timestamp with time zone NOT NULL
);

CREATE TABLE public.outbox (
    seq bigint NOT NULL,
    id uuid NOT NULL,
    aggregate_type public.aggregate_type NOT NULL,
    aggregate_id uuid NOT NULL,
    message_type public.message_type NOT NULL,
    schema_version integer NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    CONSTRAINT outbox_schema_version_check CHECK ((schema_version >= 1))
);

CREATE TABLE public.outbox_delivery (
    message_id uuid NOT NULL,
    consumer public.consumer_name NOT NULL,
    aggregate_type public.aggregate_type NOT NULL,
    aggregate_id uuid NOT NULL,
    seq bigint NOT NULL,
    not_before timestamp with time zone NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    last_error text,
    handled_at timestamp with time zone
);

ALTER TABLE public.outbox ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.outbox_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.payment_attempt (
    id uuid NOT NULL,
    session_id uuid NOT NULL,
    quote_id uuid NOT NULL,
    option_no integer NOT NULL,
    psp_account_id uuid NOT NULL,
    route_id uuid NOT NULL,
    method public.payment_method NOT NULL,
    amount_minor bigint NOT NULL,
    currency public.currency NOT NULL,
    state public.payment_attempt_state NOT NULL,
    return_url text NOT NULL,
    provider_payment_id text,
    action_kind public.payment_action_kind,
    action_url text,
    action_expires_at timestamp with time zone,
    ended_reason text,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    action_fields_secret text,
    number integer NOT NULL,
    CONSTRAINT payment_attempt_amount_minor_check CHECK ((amount_minor > 0)),
    CONSTRAINT payment_attempt_check CHECK (((action_kind IS NULL) = (action_url IS NULL))),
    CONSTRAINT payment_attempt_check1 CHECK (((action_fields_secret IS NULL) OR (action_kind = 'redirect'::public.payment_action_kind))),
    CONSTRAINT payment_attempt_number_check CHECK ((number >= 1))
);

CREATE TABLE public.payment_event (
    attempt_id uuid NOT NULL,
    vendor_event_id text NOT NULL,
    kind public.psp_event_kind NOT NULL,
    amount_minor bigint NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    inbox_id uuid NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    currency public.currency NOT NULL
);

CREATE TABLE public.probe (
    id uuid NOT NULL,
    state public.probe_state NOT NULL,
    created_at timestamp with time zone NOT NULL,
    echoed_at timestamp with time zone,
    finished_at timestamp with time zone
);

CREATE TABLE public.psp_account (
    id uuid NOT NULL,
    name text NOT NULL,
    provider public.psp_provider NOT NULL,
    kind public.provider_account_kind NOT NULL,
    base_url text NOT NULL,
    timeout_ms integer NOT NULL,
    status_mode public.psp_status_mode NOT NULL,
    capture_mode public.psp_capture_mode NOT NULL,
    create_guard public.duplicate_guard NOT NULL,
    capture_guard public.duplicate_guard NOT NULL,
    methods public.payment_method[] NOT NULL,
    poll_interval_s integer NOT NULL,
    webhook_secret text NOT NULL,
    credentials_ref text,
    created_at timestamp with time zone NOT NULL,
    settlement_mode public.psp_settlement_mode NOT NULL,
    settlement_interval_s integer NOT NULL,
    CONSTRAINT psp_account_capture_guard_check CHECK ((capture_guard <> 'compensable'::public.duplicate_guard)),
    CONSTRAINT psp_account_check CHECK (((kind = 'fake'::public.provider_account_kind) = (credentials_ref IS NULL))),
    CONSTRAINT psp_account_check1 CHECK (((provider <> 'fake'::public.psp_provider) OR (kind = 'fake'::public.provider_account_kind))),
    CONSTRAINT psp_account_create_guard_check CHECK ((create_guard <> 'compensable'::public.duplicate_guard)),
    CONSTRAINT psp_account_methods_check CHECK ((cardinality(methods) > 0)),
    CONSTRAINT psp_account_poll_interval_s_check CHECK ((poll_interval_s > 0)),
    CONSTRAINT psp_account_settlement_interval_s_check CHECK ((settlement_interval_s > 0)),
    CONSTRAINT psp_account_timeout_ms_check CHECK ((timeout_ms > 0))
);

CREATE TABLE public.psp_event_unmatched (
    account_id uuid NOT NULL,
    vendor_event_id text NOT NULL,
    reference text NOT NULL,
    inbox_id uuid NOT NULL,
    recorded_at timestamp with time zone NOT NULL
);

CREATE TABLE public.psp_inbox (
    id uuid NOT NULL,
    account_id uuid NOT NULL,
    mode public.psp_inbound_mode NOT NULL,
    body_sha256 text NOT NULL,
    body bytea NOT NULL,
    received_at timestamp with time zone NOT NULL,
    request_ref text
);

CREATE TABLE public.psp_payout_destination (
    psp_account_id uuid NOT NULL,
    currency public.currency NOT NULL,
    bank_account_id uuid NOT NULL,
    created_at timestamp with time zone NOT NULL
);

CREATE TABLE public.psp_request (
    id uuid NOT NULL,
    attempt_id uuid NOT NULL,
    operation public.psp_operation NOT NULL,
    number integer NOT NULL,
    idempotency_key text NOT NULL,
    state public.vendor_request_state NOT NULL,
    sends integer DEFAULT 0 NOT NULL,
    result text,
    created_at timestamp with time zone NOT NULL,
    completed_at timestamp with time zone,
    CONSTRAINT psp_request_number_check CHECK ((number >= 1))
);

CREATE TABLE public.psp_route (
    id uuid NOT NULL,
    merchant_id uuid,
    buyer_country character(2),
    psp_account_id uuid NOT NULL,
    effective_from timestamp with time zone NOT NULL,
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    number integer NOT NULL,
    CONSTRAINT psp_route_number_check CHECK ((number >= 1))
);

CREATE TABLE public.psp_settlement_cursor (
    account_id uuid NOT NULL,
    last_read text,
    pending text,
    started_at timestamp with time zone NOT NULL,
    pending_phase public.psp_settlement_read_phase,
    pending_after text,
    CONSTRAINT psp_settlement_cursor_check CHECK (((pending_phase IS NULL) OR (pending IS NOT NULL))),
    CONSTRAINT psp_settlement_cursor_check1 CHECK (((pending_after IS NULL) OR (pending_phase = 'lines'::public.psp_settlement_read_phase)))
);

CREATE TABLE public.quote (
    id uuid NOT NULL,
    session_id uuid NOT NULL,
    address_id uuid NOT NULL,
    market_load_id uuid NOT NULL,
    state public.quote_state NOT NULL,
    made_at timestamp with time zone NOT NULL,
    currency public.currency,
    valid_until timestamp with time zone,
    refusal_code text,
    refusal_message text,
    CONSTRAINT quote_check CHECK (((state = 'made'::public.quote_state) = ((currency IS NOT NULL) AND (valid_until IS NOT NULL)))),
    CONSTRAINT quote_check1 CHECK (((state = 'refused'::public.quote_state) = ((refusal_code IS NOT NULL) AND (refusal_message IS NOT NULL))))
);

CREATE TABLE public.quote_input (
    quote_id uuid NOT NULL,
    duty_lookup_id uuid,
    shipping_price_lookup_id uuid,
    CONSTRAINT quote_input_check CHECK (((duty_lookup_id IS NULL) <> (shipping_price_lookup_id IS NULL)))
);

CREATE TABLE public.quote_not_offered (
    quote_id uuid NOT NULL,
    not_offered_no integer NOT NULL,
    key text NOT NULL,
    reason public.not_offered_reason NOT NULL,
    CONSTRAINT quote_not_offered_not_offered_no_check CHECK ((not_offered_no >= 0))
);

CREATE TABLE public.quote_option (
    quote_id uuid NOT NULL,
    option_no integer NOT NULL,
    key text NOT NULL,
    service text NOT NULL,
    service_name text NOT NULL,
    tier public.service_tier NOT NULL,
    transit_min integer,
    transit_max integer,
    total_minor bigint NOT NULL,
    standing public.row_standing NOT NULL,
    CONSTRAINT quote_option_check CHECK (((transit_min IS NULL) = (transit_max IS NULL))),
    CONSTRAINT quote_option_option_no_check CHECK ((option_no >= 0)),
    CONSTRAINT quote_option_total_minor_check CHECK ((total_minor >= 0))
);

CREATE TABLE public.quote_part (
    quote_id uuid NOT NULL,
    option_no integer,
    part_no integer NOT NULL,
    kind public.quote_part_kind NOT NULL,
    label text NOT NULL,
    line integer,
    exact_numerator numeric NOT NULL,
    exact_denominator numeric NOT NULL,
    amount_minor bigint NOT NULL,
    rounding public.rounding_mode NOT NULL,
    collector public.landed_collector,
    source text NOT NULL,
    CONSTRAINT quote_part_exact_denominator_check CHECK ((exact_denominator > (0)::numeric)),
    CONSTRAINT quote_part_exact_whole CHECK (((scale(exact_numerator) = 0) AND (scale(exact_denominator) = 0))),
    CONSTRAINT quote_part_part_no_check CHECK ((part_no >= 0))
);

COMMENT ON COLUMN public.quote_part.exact_numerator IS 'numeric on purpose: an exact part is a product of a price (up to 10^15 minor units), FX and tax rates, and can outgrow bigint';

COMMENT ON COLUMN public.quote_part.exact_denominator IS 'numeric on purpose: see exact_numerator';

CREATE TABLE public.quote_placeholder (
    quote_id uuid NOT NULL,
    placeholder_no integer NOT NULL,
    key text NOT NULL,
    CONSTRAINT quote_placeholder_placeholder_no_check CHECK ((placeholder_no >= 0))
);

CREATE TABLE public.quote_wait (
    session_id uuid NOT NULL,
    address_id uuid NOT NULL,
    duty_lookup_id uuid,
    shipping_price_lookup_id uuid,
    CONSTRAINT quote_wait_check CHECK (((duty_lookup_id IS NULL) <> (shipping_price_lookup_id IS NULL)))
);

CREATE TABLE public.rate_card (
    load_id uuid NOT NULL,
    code text NOT NULL,
    service text NOT NULL,
    currency public.currency NOT NULL,
    effective_from date,
    effective_to date,
    fuel public.card_fuel NOT NULL,
    status public.research_status NOT NULL,
    source text NOT NULL
);

CREATE TABLE public.rate_card_rate (
    load_id uuid NOT NULL,
    rate_card text NOT NULL,
    zone text NOT NULL,
    weight_numerator bigint NOT NULL,
    weight_denominator bigint NOT NULL,
    amount_minor bigint NOT NULL,
    amount_max_minor bigint,
    CONSTRAINT rate_card_rate_amount_minor_check CHECK ((amount_minor >= 0)),
    CONSTRAINT rate_card_rate_check CHECK ((amount_max_minor >= amount_minor)),
    CONSTRAINT rate_card_rate_weight_denominator_check CHECK ((weight_denominator > 0)),
    CONSTRAINT rate_card_rate_weight_numerator_check CHECK ((weight_numerator > 0))
);

CREATE TABLE public.rate_card_zone (
    load_id uuid NOT NULL,
    rate_card text NOT NULL,
    destination_iso2 character(2) NOT NULL,
    zone text NOT NULL,
    status public.research_status NOT NULL
);

CREATE TABLE public.service_restriction (
    load_id uuid NOT NULL,
    service text NOT NULL,
    category text NOT NULL,
    rule public.restriction_rule NOT NULL,
    status public.research_status NOT NULL
);

CREATE TABLE public.settlement_exception (
    id uuid NOT NULL,
    account_id uuid NOT NULL,
    line_id uuid NOT NULL,
    kind public.settlement_exception_kind NOT NULL,
    detail text NOT NULL,
    created_at timestamp with time zone NOT NULL
);

CREATE TABLE public.settlement_exception_resolved (
    exception_id uuid NOT NULL,
    note text NOT NULL,
    resolved_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    CONSTRAINT settlement_exception_resolved_note_check CHECK ((btrim(note) <> ''::text))
);

CREATE TABLE public.settlement_line (
    id uuid NOT NULL,
    account_id uuid NOT NULL,
    vendor_line_id text NOT NULL,
    type public.settlement_line_type NOT NULL,
    vendor_type text NOT NULL,
    provider_payment_id text NOT NULL,
    our_reference text NOT NULL,
    currency public.currency NOT NULL,
    gross_numerator bigint NOT NULL,
    gross_denominator bigint NOT NULL,
    gross_minor bigint NOT NULL,
    fee_numerator bigint NOT NULL,
    fee_denominator bigint NOT NULL,
    fee_minor bigint NOT NULL,
    rounding public.rounding_mode NOT NULL,
    attempt_id uuid,
    state public.settlement_line_state NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    vendor_payout_id text NOT NULL,
    settled_at timestamp with time zone NOT NULL,
    CONSTRAINT settlement_line_check CHECK (((state <> ALL (ARRAY['waiting'::public.settlement_line_state, 'booked'::public.settlement_line_state])) OR (attempt_id IS NOT NULL))),
    CONSTRAINT settlement_line_fee_denominator_check CHECK ((fee_denominator > 0)),
    CONSTRAINT settlement_line_gross_denominator_check CHECK ((gross_denominator > 0))
);

CREATE TABLE public.settlement_payout (
    id uuid CONSTRAINT settlement_batch_id_not_null NOT NULL,
    account_id uuid CONSTRAINT settlement_batch_account_id_not_null NOT NULL,
    vendor_payout_id text CONSTRAINT settlement_batch_vendor_batch_id_not_null NOT NULL,
    currency public.currency CONSTRAINT settlement_batch_currency_not_null NOT NULL,
    net_numerator bigint CONSTRAINT settlement_batch_net_numerator_not_null NOT NULL,
    net_denominator bigint CONSTRAINT settlement_batch_net_denominator_not_null NOT NULL,
    net_minor bigint CONSTRAINT settlement_batch_net_minor_not_null NOT NULL,
    paid_out_at timestamp with time zone CONSTRAINT settlement_batch_paid_out_at_not_null NOT NULL,
    inbox_id uuid CONSTRAINT settlement_batch_inbox_id_not_null NOT NULL,
    recorded_at timestamp with time zone CONSTRAINT settlement_batch_recorded_at_not_null NOT NULL,
    booked_at timestamp with time zone,
    reconciliation public.settlement_reconciliation NOT NULL,
    difference_numerator bigint NOT NULL,
    difference_denominator bigint NOT NULL,
    rounding_minor bigint NOT NULL,
    rounding_entries integer NOT NULL,
    reconciled_at timestamp with time zone,
    CONSTRAINT settlement_batch_net_denominator_check CHECK ((net_denominator > 0)),
    CONSTRAINT settlement_payout_difference_denominator_check CHECK ((difference_denominator > 0)),
    CONSTRAINT settlement_payout_rounding_entries_check CHECK ((rounding_entries >= 0))
);

CREATE TABLE public.settlement_payout_note (
    payout_id uuid NOT NULL,
    note text NOT NULL,
    noted_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    CONSTRAINT settlement_payout_note_note_check CHECK ((btrim(note) <> ''::text))
);

CREATE TABLE public.shipment (
    id uuid NOT NULL,
    order_id uuid NOT NULL,
    sequence integer NOT NULL,
    carrier text NOT NULL,
    carrier_account_id uuid,
    service text NOT NULL,
    market_load_id uuid NOT NULL,
    weight_g integer NOT NULL,
    length_mm integer NOT NULL,
    width_mm integer NOT NULL,
    height_mm integer NOT NULL,
    ship_from_id uuid NOT NULL,
    receiver_address_id uuid NOT NULL,
    incoterm public.incoterm NOT NULL,
    booking_state public.shipment_booking_state NOT NULL,
    failure public.shipment_failure,
    detail text,
    tracking_status public.shipment_tracking_status NOT NULL,
    tracking_number text,
    export_declaration_no text,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT shipment_check CHECK (((booking_state <> 'label_failed'::public.shipment_booking_state) OR (failure IS NOT NULL))),
    CONSTRAINT shipment_check1 CHECK (((booking_state = ANY (ARRAY['label_failed'::public.shipment_booking_state, 'deduplicating'::public.shipment_booking_state])) OR (failure IS NULL))),
    CONSTRAINT shipment_check2 CHECK (((booking_state <> 'labelled'::public.shipment_booking_state) OR ((tracking_number IS NOT NULL) AND (export_declaration_no IS NOT NULL)))),
    CONSTRAINT shipment_check3 CHECK (((carrier_account_id IS NOT NULL) OR (failure = 'no_carrier_account'::public.shipment_failure))),
    CONSTRAINT shipment_height_mm_check CHECK ((height_mm > 0)),
    CONSTRAINT shipment_length_mm_check CHECK ((length_mm > 0)),
    CONSTRAINT shipment_sequence_check CHECK ((sequence >= 0)),
    CONSTRAINT shipment_weight_g_check CHECK ((weight_g > 0)),
    CONSTRAINT shipment_width_mm_check CHECK ((width_mm > 0))
);

CREATE TABLE public.shipment_customs_line (
    shipment_id uuid NOT NULL,
    line_no integer NOT NULL,
    description text NOT NULL,
    hs_code text NOT NULL,
    origin character(2) NOT NULL,
    quantity integer NOT NULL,
    value_minor bigint NOT NULL,
    currency public.currency NOT NULL,
    CONSTRAINT shipment_customs_line_description_check CHECK ((description <> ''::text)),
    CONSTRAINT shipment_customs_line_hs_code_check CHECK ((hs_code ~ '^[0-9]{6,10}$'::text)),
    CONSTRAINT shipment_customs_line_line_no_check CHECK ((line_no >= 0)),
    CONSTRAINT shipment_customs_line_quantity_check CHECK ((quantity > 0)),
    CONSTRAINT shipment_customs_line_value_minor_check CHECK ((value_minor >= 0))
);

CREATE TABLE public.shipment_document (
    shipment_id uuid NOT NULL,
    kind public.shipment_document_kind NOT NULL,
    content_type text NOT NULL,
    body bytea NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT shipment_document_body_check CHECK ((length(body) > 0))
);

CREATE TABLE public.shipping_price_lookup (
    id uuid NOT NULL,
    carrier text NOT NULL,
    service text NOT NULL,
    origin character(2) NOT NULL,
    destination character(2) NOT NULL,
    weight_g integer NOT NULL,
    length_mm integer NOT NULL,
    width_mm integer NOT NULL,
    height_mm integer NOT NULL,
    state public.shipping_price_state NOT NULL,
    calls integer DEFAULT 0 NOT NULL,
    detail text,
    total_minor bigint,
    currency public.currency,
    finished_at timestamp with time zone,
    carrier_valid_until timestamp with time zone,
    own_load_id uuid,
    own_rate_card text,
    own_total_minor bigint,
    own_currency public.currency,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    number integer NOT NULL,
    CONSTRAINT shipping_price_lookup_calls_check CHECK ((calls >= 0)),
    CONSTRAINT shipping_price_lookup_check CHECK (((state = 'answered'::public.shipping_price_state) = (total_minor IS NOT NULL))),
    CONSTRAINT shipping_price_lookup_check1 CHECK (((total_minor IS NULL) = (currency IS NULL))),
    CONSTRAINT shipping_price_lookup_check2 CHECK (((state = 'requested'::public.shipping_price_state) = (finished_at IS NULL))),
    CONSTRAINT shipping_price_lookup_check3 CHECK (((carrier_valid_until IS NULL) OR (total_minor IS NOT NULL))),
    CONSTRAINT shipping_price_lookup_check4 CHECK (((own_total_minor IS NULL) = (own_currency IS NULL))),
    CONSTRAINT shipping_price_lookup_check5 CHECK (((own_total_minor IS NULL) = (own_rate_card IS NULL))),
    CONSTRAINT shipping_price_lookup_check6 CHECK (((own_total_minor IS NULL) OR (own_load_id IS NOT NULL))),
    CONSTRAINT shipping_price_lookup_height_mm_check CHECK ((height_mm > 0)),
    CONSTRAINT shipping_price_lookup_length_mm_check CHECK ((length_mm > 0)),
    CONSTRAINT shipping_price_lookup_number_check CHECK ((number >= 1)),
    CONSTRAINT shipping_price_lookup_total_minor_check CHECK ((total_minor >= 0)),
    CONSTRAINT shipping_price_lookup_weight_g_check CHECK ((weight_g > 0)),
    CONSTRAINT shipping_price_lookup_width_mm_check CHECK ((width_mm > 0))
);

CREATE TABLE public.shipping_price_part (
    lookup_id uuid NOT NULL,
    line_no integer NOT NULL,
    kind public.carrier_price_part NOT NULL,
    name text NOT NULL,
    amount_minor bigint NOT NULL,
    CONSTRAINT shipping_price_part_amount_minor_check CHECK ((amount_minor >= 0)),
    CONSTRAINT shipping_price_part_line_no_check CHECK ((line_no >= 1))
);

CREATE TABLE public.shipping_route (
    load_id uuid NOT NULL,
    country_iso2 character(2),
    group_code text,
    rate_card text,
    source public.price_source NOT NULL,
    standing public.row_standing NOT NULL,
    service text NOT NULL,
    CONSTRAINT shipping_route_card_for_own_table CHECK (((source = 'own_table'::public.price_source) = (rate_card IS NOT NULL))),
    CONSTRAINT shipping_route_check CHECK (((country_iso2 IS NULL) <> (group_code IS NULL)))
);

CREATE TABLE public.shipping_service (
    load_id uuid NOT NULL,
    code text NOT NULL,
    carrier text NOT NULL,
    name text NOT NULL,
    origin_iso2 character(2) NOT NULL,
    tier public.service_tier NOT NULL,
    duties_paid public.duties_paid NOT NULL,
    volumetric_divisor integer,
    max_weight_numerator bigint,
    max_weight_denominator bigint,
    status public.research_status NOT NULL,
    CONSTRAINT shipping_service_check CHECK (((max_weight_numerator IS NULL) = (max_weight_denominator IS NULL))),
    CONSTRAINT shipping_service_max_weight_denominator_check CHECK ((max_weight_denominator > 0)),
    CONSTRAINT shipping_service_volumetric_divisor_check CHECK ((volumetric_divisor > 0))
);

CREATE TABLE public.shipping_surcharge (
    load_id uuid NOT NULL,
    line_no integer NOT NULL,
    service text NOT NULL,
    rate_card text,
    name text NOT NULL,
    basis public.surcharge_basis NOT NULL,
    rate_numerator bigint,
    rate_denominator bigint,
    amount_minor bigint,
    min_amount_minor bigint,
    currency public.currency NOT NULL,
    trigger public.surcharge_trigger NOT NULL,
    destinations text[] NOT NULL,
    fuel_applies public.fuel_applies NOT NULL,
    valid_until date,
    status public.research_status NOT NULL,
    source text NOT NULL,
    CONSTRAINT shipping_surcharge_amount_minor_check CHECK ((amount_minor >= 0)),
    CONSTRAINT shipping_surcharge_check CHECK (((rate_numerator IS NULL) = (rate_denominator IS NULL))),
    CONSTRAINT shipping_surcharge_min_amount_minor_check CHECK ((min_amount_minor >= 0)),
    CONSTRAINT shipping_surcharge_rate_denominator_check CHECK ((rate_denominator > 0)),
    CONSTRAINT shipping_surcharge_rate_numerator_check CHECK ((rate_numerator >= 0))
);

CREATE TABLE public.shipping_transit (
    load_id uuid NOT NULL,
    service text NOT NULL,
    country_iso2 character(2),
    group_code text,
    days_min integer NOT NULL,
    days_max integer NOT NULL,
    status public.research_status NOT NULL,
    CONSTRAINT shipping_transit_check CHECK (((country_iso2 IS NULL) <> (group_code IS NULL))),
    CONSTRAINT shipping_transit_check1 CHECK ((days_max >= days_min)),
    CONSTRAINT shipping_transit_days_min_check CHECK ((days_min >= 0))
);

CREATE TABLE public.sku_classification (
    id uuid NOT NULL,
    merchant_id uuid NOT NULL,
    merchant_sku text NOT NULL,
    hs_code text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    number integer NOT NULL,
    CONSTRAINT sku_classification_hs_code_check CHECK ((hs_code ~ '^[0-9]{6,10}$'::text)),
    CONSTRAINT sku_classification_merchant_sku_check CHECK ((merchant_sku <> ''::text)),
    CONSTRAINT sku_classification_number_check CHECK ((number >= 1))
);

ALTER TABLE ONLY public.api_idempotency
    ADD CONSTRAINT api_idempotency_pkey PRIMARY KEY (merchant_id, key);

ALTER TABLE ONLY public.api_key
    ADD CONSTRAINT api_key_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.bank_account
    ADD CONSTRAINT bank_account_name_key UNIQUE (name);

ALTER TABLE ONLY public.bank_account
    ADD CONSTRAINT bank_account_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.bank_balance_shown
    ADD CONSTRAINT bank_balance_shown_pkey PRIMARY KEY (bank_account_id);

ALTER TABLE ONLY public.bank_cursor
    ADD CONSTRAINT bank_cursor_pkey PRIMARY KEY (bank_account_id);

ALTER TABLE ONLY public.bank_entry
    ADD CONSTRAINT bank_entry_bank_account_id_vendor_entry_id_key UNIQUE (bank_account_id, vendor_entry_id);

ALTER TABLE ONLY public.bank_entry_note
    ADD CONSTRAINT bank_entry_note_pkey PRIMARY KEY (entry_id);

ALTER TABLE ONLY public.bank_entry
    ADD CONSTRAINT bank_entry_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.bank_inbox
    ADD CONSTRAINT bank_inbox_bank_account_id_body_sha256_key UNIQUE (bank_account_id, body_sha256);

ALTER TABLE ONLY public.bank_inbox
    ADD CONSTRAINT bank_inbox_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.bank_match
    ADD CONSTRAINT bank_match_payout_id_key UNIQUE (payout_id);

ALTER TABLE ONLY public.bank_match
    ADD CONSTRAINT bank_match_pkey PRIMARY KEY (entry_id);

ALTER TABLE ONLY public.carrier_account
    ADD CONSTRAINT carrier_account_carrier_key UNIQUE (carrier);

ALTER TABLE ONLY public.carrier_account
    ADD CONSTRAINT carrier_account_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.carrier_event_unmatched
    ADD CONSTRAINT carrier_event_unmatched_pkey PRIMARY KEY (account_id, carrier_event_id);

ALTER TABLE ONLY public.carrier_inbox
    ADD CONSTRAINT carrier_inbox_account_id_body_sha256_key UNIQUE (account_id, body_sha256);

ALTER TABLE ONLY public.carrier_inbox
    ADD CONSTRAINT carrier_inbox_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.carrier_request
    ADD CONSTRAINT carrier_request_idempotency_key_key UNIQUE (idempotency_key);

ALTER TABLE ONLY public.carrier_request
    ADD CONSTRAINT carrier_request_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.carrier_request
    ADD CONSTRAINT carrier_request_shipment_id_operation_number_key UNIQUE (shipment_id, operation, number);

ALTER TABLE ONLY public.checkout_address
    ADD CONSTRAINT checkout_address_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.checkout_session_line
    ADD CONSTRAINT checkout_session_line_pkey PRIMARY KEY (session_id, line_no);

ALTER TABLE ONLY public.checkout_session
    ADD CONSTRAINT checkout_session_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.duty_answer
    ADD CONSTRAINT duty_answer_pkey PRIMARY KEY (lookup_id, charge);

ALTER TABLE ONLY public.duty_lookup
    ADD CONSTRAINT duty_lookup_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.duty_lookup
    ADD CONSTRAINT duty_lookup_vendor_name_destination_origin_hs_code_key UNIQUE (vendor_name, destination, origin, hs_code);

ALTER TABLE ONLY public.duty_source
    ADD CONSTRAINT duty_source_pkey PRIMARY KEY (load_id, iso2);

ALTER TABLE ONLY public.duty_vendor_account
    ADD CONSTRAINT duty_vendor_account_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.duty_vendor_account
    ADD CONSTRAINT duty_vendor_account_vendor_name_key UNIQUE (vendor_name);

ALTER TABLE ONLY public.echo_account
    ADD CONSTRAINT echo_account_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.echo_inbox
    ADD CONSTRAINT echo_inbox_account_id_body_sha256_key UNIQUE (account_id, body_sha256);

ALTER TABLE ONLY public.echo_inbox
    ADD CONSTRAINT echo_inbox_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.echo_job_event
    ADD CONSTRAINT echo_job_event_pkey PRIMARY KEY (echo_job_id, vendor_event_id);

ALTER TABLE ONLY public.echo_job_milestone
    ADD CONSTRAINT echo_job_milestone_pkey PRIMARY KEY (echo_job_id, status);

ALTER TABLE ONLY public.echo_job
    ADD CONSTRAINT echo_job_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.echo_report_cursor
    ADD CONSTRAINT echo_report_cursor_pkey PRIMARY KEY (account_id);

ALTER TABLE ONLY public.echo_request
    ADD CONSTRAINT echo_request_echo_job_id_operation_number_key UNIQUE (echo_job_id, operation, number);

ALTER TABLE ONLY public.echo_request
    ADD CONSTRAINT echo_request_idempotency_key_key UNIQUE (idempotency_key);

ALTER TABLE ONLY public.echo_request
    ADD CONSTRAINT echo_request_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.fee_rule
    ADD CONSTRAINT fee_rule_pkey PRIMARY KEY (load_id, line_no);

ALTER TABLE ONLY public.hs_rate
    ADD CONSTRAINT hs_rate_pkey PRIMARY KEY (load_id, line_no);

ALTER TABLE ONLY public.inbox
    ADD CONSTRAINT inbox_pkey PRIMARY KEY (consumer, message_id);

ALTER TABLE ONLY public.invoice_line
    ADD CONSTRAINT invoice_line_pkey PRIMARY KEY (invoice_id, line_no);

ALTER TABLE ONLY public.invoice
    ADD CONSTRAINT invoice_number_text_key UNIQUE (number_text);

ALTER TABLE ONLY public.invoice
    ADD CONSTRAINT invoice_order_id_key UNIQUE (order_id);

ALTER TABLE ONLY public.invoice
    ADD CONSTRAINT invoice_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.invoice
    ADD CONSTRAINT invoice_series_number_key UNIQUE (series, number);

ALTER TABLE ONLY public.invoice_series
    ADD CONSTRAINT invoice_series_pkey PRIMARY KEY (code);

ALTER TABLE ONLY public.journal_entry
    ADD CONSTRAINT journal_entry_idempotency_key_key UNIQUE (idempotency_key);

ALTER TABLE ONLY public.journal_entry
    ADD CONSTRAINT journal_entry_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.journal_line
    ADD CONSTRAINT journal_line_pkey PRIMARY KEY (entry_id, line_no);

ALTER TABLE ONLY public.landed_rate
    ADD CONSTRAINT landed_rate_pkey PRIMARY KEY (load_id, line_no);

ALTER TABLE ONLY public.market_category
    ADD CONSTRAINT market_category_pkey PRIMARY KEY (load_id, category);

ALTER TABLE ONLY public.market_country
    ADD CONSTRAINT market_country_pkey PRIMARY KEY (load_id, iso2);

ALTER TABLE ONLY public.market_fx_rate
    ADD CONSTRAINT market_fx_rate_pkey PRIMARY KEY (load_id, base_currency, quote_currency);

ALTER TABLE ONLY public.market_group_member
    ADD CONSTRAINT market_group_member_pkey PRIMARY KEY (load_id, group_code, iso2);

ALTER TABLE ONLY public.market_group
    ADD CONSTRAINT market_group_pkey PRIMARY KEY (load_id, code);

ALTER TABLE ONLY public.market_load
    ADD CONSTRAINT market_load_number_key UNIQUE (number);

ALTER TABLE ONLY public.market_load
    ADD CONSTRAINT market_load_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.market_registration
    ADD CONSTRAINT market_registration_pkey PRIMARY KEY (load_id, iso2, scheme);

ALTER TABLE ONLY public.merchant_kyb_change
    ADD CONSTRAINT merchant_kyb_change_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.merchant
    ADD CONSTRAINT merchant_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.merchant_ship_from
    ADD CONSTRAINT merchant_ship_from_merchant_id_number_key UNIQUE (merchant_id, number);

ALTER TABLE ONLY public.merchant_ship_from
    ADD CONSTRAINT merchant_ship_from_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.merchant_vendor_asks
    ADD CONSTRAINT merchant_vendor_asks_pkey PRIMARY KEY (merchant_id, day);

ALTER TABLE ONLY public.order_
    ADD CONSTRAINT order__attempt_id_key UNIQUE (attempt_id);

ALTER TABLE ONLY public.order_
    ADD CONSTRAINT order__buyer_token_key UNIQUE (buyer_token);

ALTER TABLE ONLY public.order_
    ADD CONSTRAINT order__pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.order_
    ADD CONSTRAINT order__session_id_key UNIQUE (session_id);

ALTER TABLE ONLY public.outbox_delivery
    ADD CONSTRAINT outbox_delivery_pkey PRIMARY KEY (message_id, consumer);

ALTER TABLE ONLY public.outbox
    ADD CONSTRAINT outbox_id_key UNIQUE (id);

ALTER TABLE ONLY public.outbox
    ADD CONSTRAINT outbox_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY public.payment_attempt
    ADD CONSTRAINT payment_attempt_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.payment_attempt
    ADD CONSTRAINT payment_attempt_session_id_number_key UNIQUE (session_id, number);

ALTER TABLE ONLY public.payment_event
    ADD CONSTRAINT payment_event_pkey PRIMARY KEY (attempt_id, vendor_event_id);

ALTER TABLE ONLY public.probe
    ADD CONSTRAINT probe_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.psp_account
    ADD CONSTRAINT psp_account_name_key UNIQUE (name);

ALTER TABLE ONLY public.psp_account
    ADD CONSTRAINT psp_account_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.psp_event_unmatched
    ADD CONSTRAINT psp_event_unmatched_pkey PRIMARY KEY (account_id, vendor_event_id);

ALTER TABLE ONLY public.psp_inbox
    ADD CONSTRAINT psp_inbox_account_id_body_sha256_key UNIQUE (account_id, body_sha256);

ALTER TABLE ONLY public.psp_inbox
    ADD CONSTRAINT psp_inbox_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.psp_payout_destination
    ADD CONSTRAINT psp_payout_destination_pkey PRIMARY KEY (psp_account_id, currency);

ALTER TABLE ONLY public.psp_request
    ADD CONSTRAINT psp_request_attempt_id_operation_number_key UNIQUE (attempt_id, operation, number);

ALTER TABLE ONLY public.psp_request
    ADD CONSTRAINT psp_request_idempotency_key_key UNIQUE (idempotency_key);

ALTER TABLE ONLY public.psp_request
    ADD CONSTRAINT psp_request_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.psp_route
    ADD CONSTRAINT psp_route_number_key UNIQUE (number);

ALTER TABLE ONLY public.psp_route
    ADD CONSTRAINT psp_route_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.psp_settlement_cursor
    ADD CONSTRAINT psp_settlement_cursor_pkey PRIMARY KEY (account_id);

ALTER TABLE ONLY public.quote_input
    ADD CONSTRAINT quote_input_quote_id_duty_lookup_id_shipping_price_lookup_i_key UNIQUE NULLS NOT DISTINCT (quote_id, duty_lookup_id, shipping_price_lookup_id);

ALTER TABLE ONLY public.quote_not_offered
    ADD CONSTRAINT quote_not_offered_pkey PRIMARY KEY (quote_id, not_offered_no);

ALTER TABLE ONLY public.quote_option
    ADD CONSTRAINT quote_option_pkey PRIMARY KEY (quote_id, option_no);

ALTER TABLE ONLY public.quote_part
    ADD CONSTRAINT quote_part_quote_id_option_no_part_no_key UNIQUE NULLS NOT DISTINCT (quote_id, option_no, part_no);

ALTER TABLE ONLY public.quote
    ADD CONSTRAINT quote_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.quote_placeholder
    ADD CONSTRAINT quote_placeholder_pkey PRIMARY KEY (quote_id, placeholder_no);

ALTER TABLE ONLY public.quote_wait
    ADD CONSTRAINT quote_wait_address_id_duty_lookup_id_shipping_price_lookup__key UNIQUE NULLS NOT DISTINCT (address_id, duty_lookup_id, shipping_price_lookup_id);

ALTER TABLE ONLY public.rate_card
    ADD CONSTRAINT rate_card_pkey PRIMARY KEY (load_id, code);

ALTER TABLE ONLY public.rate_card_rate
    ADD CONSTRAINT rate_card_rate_pkey PRIMARY KEY (load_id, rate_card, zone, weight_numerator, weight_denominator);

ALTER TABLE ONLY public.rate_card_zone
    ADD CONSTRAINT rate_card_zone_pkey PRIMARY KEY (load_id, rate_card, destination_iso2);

ALTER TABLE ONLY public.service_restriction
    ADD CONSTRAINT service_restriction_pkey PRIMARY KEY (load_id, service, category);

ALTER TABLE ONLY public.settlement_payout
    ADD CONSTRAINT settlement_batch_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.settlement_exception
    ADD CONSTRAINT settlement_exception_line_id_key UNIQUE (line_id);

ALTER TABLE ONLY public.settlement_exception
    ADD CONSTRAINT settlement_exception_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.settlement_exception_resolved
    ADD CONSTRAINT settlement_exception_resolved_pkey PRIMARY KEY (exception_id);

ALTER TABLE ONLY public.settlement_line
    ADD CONSTRAINT settlement_line_account_id_vendor_line_id_key UNIQUE (account_id, vendor_line_id);

ALTER TABLE ONLY public.settlement_line
    ADD CONSTRAINT settlement_line_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.settlement_payout
    ADD CONSTRAINT settlement_payout_account_id_vendor_payout_id_key UNIQUE (account_id, vendor_payout_id);

ALTER TABLE ONLY public.settlement_payout_note
    ADD CONSTRAINT settlement_payout_note_pkey PRIMARY KEY (payout_id);

ALTER TABLE ONLY public.shipment
    ADD CONSTRAINT shipment_carrier_account_id_tracking_number_key UNIQUE (carrier_account_id, tracking_number);

ALTER TABLE ONLY public.shipment_customs_line
    ADD CONSTRAINT shipment_customs_line_pkey PRIMARY KEY (shipment_id, line_no);

ALTER TABLE ONLY public.shipment_document
    ADD CONSTRAINT shipment_document_pkey PRIMARY KEY (shipment_id, kind);

ALTER TABLE ONLY public.shipment
    ADD CONSTRAINT shipment_order_id_sequence_key UNIQUE (order_id, sequence);

ALTER TABLE ONLY public.shipment
    ADD CONSTRAINT shipment_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.shipping_price_lookup
    ADD CONSTRAINT shipping_price_lookup_carrier_service_origin_destination_we_key UNIQUE (carrier, service, origin, destination, weight_g, length_mm, width_mm, height_mm, number);

ALTER TABLE ONLY public.shipping_price_lookup
    ADD CONSTRAINT shipping_price_lookup_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.shipping_price_part
    ADD CONSTRAINT shipping_price_part_pkey PRIMARY KEY (lookup_id, line_no);

ALTER TABLE ONLY public.shipping_route
    ADD CONSTRAINT shipping_route_one_per_service UNIQUE NULLS NOT DISTINCT (load_id, country_iso2, group_code, service);

ALTER TABLE ONLY public.shipping_service
    ADD CONSTRAINT shipping_service_pkey PRIMARY KEY (load_id, code);

ALTER TABLE ONLY public.shipping_surcharge
    ADD CONSTRAINT shipping_surcharge_pkey PRIMARY KEY (load_id, line_no);

ALTER TABLE ONLY public.shipping_transit
    ADD CONSTRAINT shipping_transit_load_id_service_country_iso2_group_code_key UNIQUE NULLS NOT DISTINCT (load_id, service, country_iso2, group_code);

ALTER TABLE ONLY public.sku_classification
    ADD CONSTRAINT sku_classification_merchant_id_merchant_sku_number_key UNIQUE (merchant_id, merchant_sku, number);

ALTER TABLE ONLY public.sku_classification
    ADD CONSTRAINT sku_classification_pkey PRIMARY KEY (id);

CREATE INDEX carrier_event_unmatched_by_tracking_number ON public.carrier_event_unmatched USING btree (account_id, tracking_number);

CREATE INDEX checkout_address_by_session ON public.checkout_address USING btree (session_id, id);

CREATE INDEX checkout_session_by_merchant ON public.checkout_session USING btree (merchant_id, id);

CREATE INDEX journal_line_account ON public.journal_line USING btree (account_kind, account_scope, currency);

CREATE INDEX merchant_kyb_change_by_merchant ON public.merchant_kyb_change USING btree (merchant_id, id);

CREATE INDEX outbox_delivery_due ON public.outbox_delivery USING btree (not_before) WHERE (handled_at IS NULL);

CREATE UNIQUE INDEX payment_attempt_one_captured ON public.payment_attempt USING btree (session_id) WHERE (state = 'captured'::public.payment_attempt_state);

CREATE UNIQUE INDEX payment_attempt_one_open ON public.payment_attempt USING btree (session_id) WHERE (state = ANY (ARRAY['requested'::public.payment_attempt_state, 'action_required'::public.payment_attempt_state, 'authorised'::public.payment_attempt_state, 'cancelling'::public.payment_attempt_state]));

CREATE INDEX quote_by_session ON public.quote USING btree (session_id, id);

CREATE INDEX quote_wait_by_duty ON public.quote_wait USING btree (duty_lookup_id) WHERE (duty_lookup_id IS NOT NULL);

CREATE INDEX quote_wait_by_price ON public.quote_wait USING btree (shipping_price_lookup_id) WHERE (shipping_price_lookup_id IS NOT NULL);

CREATE INDEX settlement_line_by_attempt ON public.settlement_line USING btree (attempt_id);

CREATE INDEX settlement_line_by_payout ON public.settlement_line USING btree (account_id, vendor_payout_id);

CREATE UNIQUE INDEX settlement_line_one_booked_capture ON public.settlement_line USING btree (attempt_id) WHERE ((type = 'capture'::public.settlement_line_type) AND (state = 'booked'::public.settlement_line_state));

CREATE INDEX shipment_by_state ON public.shipment USING btree (booking_state, id);

CREATE UNIQUE INDEX shipping_price_one_open ON public.shipping_price_lookup USING btree (carrier, service, origin, destination, weight_g, length_mm, width_mm, height_mm) WHERE (state = 'requested'::public.shipping_price_state);

ALTER TABLE ONLY public.api_idempotency
    ADD CONSTRAINT api_idempotency_merchant_id_fkey FOREIGN KEY (merchant_id) REFERENCES public.merchant(id);

ALTER TABLE ONLY public.api_key
    ADD CONSTRAINT api_key_merchant_id_fkey FOREIGN KEY (merchant_id) REFERENCES public.merchant(id);

ALTER TABLE ONLY public.bank_balance_shown
    ADD CONSTRAINT bank_balance_shown_bank_account_id_fkey FOREIGN KEY (bank_account_id) REFERENCES public.bank_account(id);

ALTER TABLE ONLY public.bank_balance_shown
    ADD CONSTRAINT bank_balance_shown_inbox_id_fkey FOREIGN KEY (inbox_id) REFERENCES public.bank_inbox(id);

ALTER TABLE ONLY public.bank_cursor
    ADD CONSTRAINT bank_cursor_bank_account_id_fkey FOREIGN KEY (bank_account_id) REFERENCES public.bank_account(id);

ALTER TABLE ONLY public.bank_entry
    ADD CONSTRAINT bank_entry_bank_account_id_fkey FOREIGN KEY (bank_account_id) REFERENCES public.bank_account(id);

ALTER TABLE ONLY public.bank_entry
    ADD CONSTRAINT bank_entry_inbox_id_fkey FOREIGN KEY (inbox_id) REFERENCES public.bank_inbox(id);

ALTER TABLE ONLY public.bank_entry_note
    ADD CONSTRAINT bank_entry_note_entry_id_fkey FOREIGN KEY (entry_id) REFERENCES public.bank_entry(id);

ALTER TABLE ONLY public.bank_inbox
    ADD CONSTRAINT bank_inbox_bank_account_id_fkey FOREIGN KEY (bank_account_id) REFERENCES public.bank_account(id);

ALTER TABLE ONLY public.bank_match
    ADD CONSTRAINT bank_match_entry_id_fkey FOREIGN KEY (entry_id) REFERENCES public.bank_entry(id);

ALTER TABLE ONLY public.bank_match
    ADD CONSTRAINT bank_match_payout_id_fkey FOREIGN KEY (payout_id) REFERENCES public.settlement_payout(id);

ALTER TABLE ONLY public.carrier_event_unmatched
    ADD CONSTRAINT carrier_event_unmatched_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.carrier_account(id);

ALTER TABLE ONLY public.carrier_event_unmatched
    ADD CONSTRAINT carrier_event_unmatched_inbox_id_fkey FOREIGN KEY (inbox_id) REFERENCES public.carrier_inbox(id);

ALTER TABLE ONLY public.carrier_inbox
    ADD CONSTRAINT carrier_inbox_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.carrier_account(id);

ALTER TABLE ONLY public.carrier_request
    ADD CONSTRAINT carrier_request_shipment_id_fkey FOREIGN KEY (shipment_id) REFERENCES public.shipment(id);

ALTER TABLE ONLY public.checkout_address
    ADD CONSTRAINT checkout_address_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.checkout_session(id);

ALTER TABLE ONLY public.checkout_session
    ADD CONSTRAINT checkout_session_address_id_fkey FOREIGN KEY (address_id) REFERENCES public.checkout_address(id);

ALTER TABLE ONLY public.checkout_session_line
    ADD CONSTRAINT checkout_session_line_classification_id_fkey FOREIGN KEY (classification_id) REFERENCES public.sku_classification(id);

ALTER TABLE ONLY public.checkout_session_line
    ADD CONSTRAINT checkout_session_line_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.checkout_session(id);

ALTER TABLE ONLY public.checkout_session
    ADD CONSTRAINT checkout_session_merchant_id_fkey FOREIGN KEY (merchant_id) REFERENCES public.merchant(id);

ALTER TABLE ONLY public.checkout_session
    ADD CONSTRAINT checkout_session_quote_id_fkey FOREIGN KEY (quote_id) REFERENCES public.quote(id);

ALTER TABLE ONLY public.duty_answer
    ADD CONSTRAINT duty_answer_compared_load_id_fkey FOREIGN KEY (compared_load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.duty_answer
    ADD CONSTRAINT duty_answer_lookup_id_fkey FOREIGN KEY (lookup_id) REFERENCES public.duty_lookup(id);

ALTER TABLE ONLY public.duty_lookup
    ADD CONSTRAINT duty_lookup_vendor_name_fkey FOREIGN KEY (vendor_name) REFERENCES public.duty_vendor_account(vendor_name);

ALTER TABLE ONLY public.duty_source
    ADD CONSTRAINT duty_source_load_id_iso2_fkey FOREIGN KEY (load_id, iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.echo_inbox
    ADD CONSTRAINT echo_inbox_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.echo_account(id);

ALTER TABLE ONLY public.echo_job
    ADD CONSTRAINT echo_job_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.echo_account(id);

ALTER TABLE ONLY public.echo_job_event
    ADD CONSTRAINT echo_job_event_echo_job_id_fkey FOREIGN KEY (echo_job_id) REFERENCES public.echo_job(id);

ALTER TABLE ONLY public.echo_job_event
    ADD CONSTRAINT echo_job_event_inbox_id_fkey FOREIGN KEY (inbox_id) REFERENCES public.echo_inbox(id);

ALTER TABLE ONLY public.echo_job_milestone
    ADD CONSTRAINT echo_job_milestone_echo_job_id_fkey FOREIGN KEY (echo_job_id) REFERENCES public.echo_job(id);

ALTER TABLE ONLY public.echo_report_cursor
    ADD CONSTRAINT echo_report_cursor_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.echo_account(id);

ALTER TABLE ONLY public.echo_request
    ADD CONSTRAINT echo_request_echo_job_id_fkey FOREIGN KEY (echo_job_id) REFERENCES public.echo_job(id);

ALTER TABLE ONLY public.fee_rule
    ADD CONSTRAINT fee_rule_load_id_country_iso2_fkey FOREIGN KEY (load_id, country_iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.fee_rule
    ADD CONSTRAINT fee_rule_load_id_fkey FOREIGN KEY (load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.fee_rule
    ADD CONSTRAINT fee_rule_load_id_group_code_fkey FOREIGN KEY (load_id, group_code) REFERENCES public.market_group(load_id, code);

ALTER TABLE ONLY public.hs_rate
    ADD CONSTRAINT hs_rate_load_id_country_iso2_fkey FOREIGN KEY (load_id, country_iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.hs_rate
    ADD CONSTRAINT hs_rate_load_id_fkey FOREIGN KEY (load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.hs_rate
    ADD CONSTRAINT hs_rate_load_id_group_code_fkey FOREIGN KEY (load_id, group_code) REFERENCES public.market_group(load_id, code);

ALTER TABLE ONLY public.hs_rate
    ADD CONSTRAINT hs_rate_load_id_origin_iso2_fkey FOREIGN KEY (load_id, origin_iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.inbox
    ADD CONSTRAINT inbox_message_id_fkey FOREIGN KEY (message_id) REFERENCES public.outbox(id);

ALTER TABLE ONLY public.invoice_line
    ADD CONSTRAINT invoice_line_invoice_id_fkey FOREIGN KEY (invoice_id) REFERENCES public.invoice(id);

ALTER TABLE ONLY public.invoice
    ADD CONSTRAINT invoice_order_id_fkey FOREIGN KEY (order_id) REFERENCES public.order_(id);

ALTER TABLE ONLY public.invoice
    ADD CONSTRAINT invoice_series_fkey FOREIGN KEY (series) REFERENCES public.invoice_series(code);

ALTER TABLE ONLY public.journal_line
    ADD CONSTRAINT journal_line_entry_id_fkey FOREIGN KEY (entry_id) REFERENCES public.journal_entry(id);

ALTER TABLE ONLY public.landed_rate
    ADD CONSTRAINT landed_rate_load_id_category_fkey FOREIGN KEY (load_id, category) REFERENCES public.market_category(load_id, category);

ALTER TABLE ONLY public.landed_rate
    ADD CONSTRAINT landed_rate_load_id_country_iso2_fkey FOREIGN KEY (load_id, country_iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.landed_rate
    ADD CONSTRAINT landed_rate_load_id_fkey FOREIGN KEY (load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.landed_rate
    ADD CONSTRAINT landed_rate_load_id_group_code_fkey FOREIGN KEY (load_id, group_code) REFERENCES public.market_group(load_id, code);

ALTER TABLE ONLY public.market_category
    ADD CONSTRAINT market_category_load_id_fkey FOREIGN KEY (load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.market_country
    ADD CONSTRAINT market_country_load_id_fkey FOREIGN KEY (load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.market_fx_rate
    ADD CONSTRAINT market_fx_rate_load_id_fkey FOREIGN KEY (load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.market_group
    ADD CONSTRAINT market_group_load_id_fkey FOREIGN KEY (load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.market_group_member
    ADD CONSTRAINT market_group_member_load_id_group_code_fkey FOREIGN KEY (load_id, group_code) REFERENCES public.market_group(load_id, code);

ALTER TABLE ONLY public.market_group_member
    ADD CONSTRAINT market_group_member_load_id_iso2_fkey FOREIGN KEY (load_id, iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.market_registration
    ADD CONSTRAINT market_registration_load_id_iso2_fkey FOREIGN KEY (load_id, iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.merchant_kyb_change
    ADD CONSTRAINT merchant_kyb_change_merchant_id_fkey FOREIGN KEY (merchant_id) REFERENCES public.merchant(id);

ALTER TABLE ONLY public.merchant_ship_from
    ADD CONSTRAINT merchant_ship_from_merchant_id_fkey FOREIGN KEY (merchant_id) REFERENCES public.merchant(id);

ALTER TABLE ONLY public.merchant_vendor_asks
    ADD CONSTRAINT merchant_vendor_asks_merchant_id_fkey FOREIGN KEY (merchant_id) REFERENCES public.merchant(id);

ALTER TABLE ONLY public.order_
    ADD CONSTRAINT order__address_id_fkey FOREIGN KEY (address_id) REFERENCES public.checkout_address(id);

ALTER TABLE ONLY public.order_
    ADD CONSTRAINT order__attempt_id_fkey FOREIGN KEY (attempt_id) REFERENCES public.payment_attempt(id);

ALTER TABLE ONLY public.order_
    ADD CONSTRAINT order__merchant_id_fkey FOREIGN KEY (merchant_id) REFERENCES public.merchant(id);

ALTER TABLE ONLY public.order_
    ADD CONSTRAINT order__quote_id_fkey FOREIGN KEY (quote_id) REFERENCES public.quote(id);

ALTER TABLE ONLY public.order_
    ADD CONSTRAINT order__session_id_fkey FOREIGN KEY (session_id) REFERENCES public.checkout_session(id);

ALTER TABLE ONLY public.outbox_delivery
    ADD CONSTRAINT outbox_delivery_message_id_fkey FOREIGN KEY (message_id) REFERENCES public.outbox(id);

ALTER TABLE ONLY public.payment_attempt
    ADD CONSTRAINT payment_attempt_psp_account_id_fkey FOREIGN KEY (psp_account_id) REFERENCES public.psp_account(id);

ALTER TABLE ONLY public.payment_attempt
    ADD CONSTRAINT payment_attempt_quote_id_fkey FOREIGN KEY (quote_id) REFERENCES public.quote(id);

ALTER TABLE ONLY public.payment_attempt
    ADD CONSTRAINT payment_attempt_quote_id_option_no_fkey FOREIGN KEY (quote_id, option_no) REFERENCES public.quote_option(quote_id, option_no);

ALTER TABLE ONLY public.payment_attempt
    ADD CONSTRAINT payment_attempt_route_id_fkey FOREIGN KEY (route_id) REFERENCES public.psp_route(id);

ALTER TABLE ONLY public.payment_attempt
    ADD CONSTRAINT payment_attempt_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.checkout_session(id);

ALTER TABLE ONLY public.payment_event
    ADD CONSTRAINT payment_event_attempt_id_fkey FOREIGN KEY (attempt_id) REFERENCES public.payment_attempt(id);

ALTER TABLE ONLY public.payment_event
    ADD CONSTRAINT payment_event_inbox_id_fkey FOREIGN KEY (inbox_id) REFERENCES public.psp_inbox(id);

ALTER TABLE ONLY public.psp_event_unmatched
    ADD CONSTRAINT psp_event_unmatched_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.psp_account(id);

ALTER TABLE ONLY public.psp_event_unmatched
    ADD CONSTRAINT psp_event_unmatched_inbox_id_fkey FOREIGN KEY (inbox_id) REFERENCES public.psp_inbox(id);

ALTER TABLE ONLY public.psp_inbox
    ADD CONSTRAINT psp_inbox_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.psp_account(id);

ALTER TABLE ONLY public.psp_payout_destination
    ADD CONSTRAINT psp_payout_destination_bank_account_id_fkey FOREIGN KEY (bank_account_id) REFERENCES public.bank_account(id);

ALTER TABLE ONLY public.psp_payout_destination
    ADD CONSTRAINT psp_payout_destination_psp_account_id_fkey FOREIGN KEY (psp_account_id) REFERENCES public.psp_account(id);

ALTER TABLE ONLY public.psp_request
    ADD CONSTRAINT psp_request_attempt_id_fkey FOREIGN KEY (attempt_id) REFERENCES public.payment_attempt(id);

ALTER TABLE ONLY public.psp_route
    ADD CONSTRAINT psp_route_merchant_id_fkey FOREIGN KEY (merchant_id) REFERENCES public.merchant(id);

ALTER TABLE ONLY public.psp_route
    ADD CONSTRAINT psp_route_psp_account_id_fkey FOREIGN KEY (psp_account_id) REFERENCES public.psp_account(id);

ALTER TABLE ONLY public.psp_settlement_cursor
    ADD CONSTRAINT psp_settlement_cursor_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.psp_account(id);

ALTER TABLE ONLY public.quote
    ADD CONSTRAINT quote_address_id_fkey FOREIGN KEY (address_id) REFERENCES public.checkout_address(id);

ALTER TABLE ONLY public.quote_input
    ADD CONSTRAINT quote_input_duty_lookup_id_fkey FOREIGN KEY (duty_lookup_id) REFERENCES public.duty_lookup(id);

ALTER TABLE ONLY public.quote_input
    ADD CONSTRAINT quote_input_quote_id_fkey FOREIGN KEY (quote_id) REFERENCES public.quote(id);

ALTER TABLE ONLY public.quote_input
    ADD CONSTRAINT quote_input_shipping_price_lookup_id_fkey FOREIGN KEY (shipping_price_lookup_id) REFERENCES public.shipping_price_lookup(id);

ALTER TABLE ONLY public.quote
    ADD CONSTRAINT quote_market_load_id_fkey FOREIGN KEY (market_load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.quote_not_offered
    ADD CONSTRAINT quote_not_offered_quote_id_fkey FOREIGN KEY (quote_id) REFERENCES public.quote(id);

ALTER TABLE ONLY public.quote_option
    ADD CONSTRAINT quote_option_quote_id_fkey FOREIGN KEY (quote_id) REFERENCES public.quote(id);

ALTER TABLE ONLY public.quote_part
    ADD CONSTRAINT quote_part_quote_id_fkey FOREIGN KEY (quote_id) REFERENCES public.quote(id);

ALTER TABLE ONLY public.quote_part
    ADD CONSTRAINT quote_part_quote_id_option_no_fkey FOREIGN KEY (quote_id, option_no) REFERENCES public.quote_option(quote_id, option_no);

ALTER TABLE ONLY public.quote_placeholder
    ADD CONSTRAINT quote_placeholder_quote_id_fkey FOREIGN KEY (quote_id) REFERENCES public.quote(id);

ALTER TABLE ONLY public.quote
    ADD CONSTRAINT quote_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.checkout_session(id);

ALTER TABLE ONLY public.quote_wait
    ADD CONSTRAINT quote_wait_address_id_fkey FOREIGN KEY (address_id) REFERENCES public.checkout_address(id);

ALTER TABLE ONLY public.quote_wait
    ADD CONSTRAINT quote_wait_duty_lookup_id_fkey FOREIGN KEY (duty_lookup_id) REFERENCES public.duty_lookup(id);

ALTER TABLE ONLY public.quote_wait
    ADD CONSTRAINT quote_wait_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.checkout_session(id);

ALTER TABLE ONLY public.quote_wait
    ADD CONSTRAINT quote_wait_shipping_price_lookup_id_fkey FOREIGN KEY (shipping_price_lookup_id) REFERENCES public.shipping_price_lookup(id);

ALTER TABLE ONLY public.rate_card
    ADD CONSTRAINT rate_card_load_id_service_fkey FOREIGN KEY (load_id, service) REFERENCES public.shipping_service(load_id, code);

ALTER TABLE ONLY public.rate_card_rate
    ADD CONSTRAINT rate_card_rate_load_id_rate_card_fkey FOREIGN KEY (load_id, rate_card) REFERENCES public.rate_card(load_id, code);

ALTER TABLE ONLY public.rate_card_zone
    ADD CONSTRAINT rate_card_zone_load_id_destination_iso2_fkey FOREIGN KEY (load_id, destination_iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.rate_card_zone
    ADD CONSTRAINT rate_card_zone_load_id_rate_card_fkey FOREIGN KEY (load_id, rate_card) REFERENCES public.rate_card(load_id, code);

ALTER TABLE ONLY public.service_restriction
    ADD CONSTRAINT service_restriction_load_id_category_fkey FOREIGN KEY (load_id, category) REFERENCES public.market_category(load_id, category);

ALTER TABLE ONLY public.service_restriction
    ADD CONSTRAINT service_restriction_load_id_service_fkey FOREIGN KEY (load_id, service) REFERENCES public.shipping_service(load_id, code);

ALTER TABLE ONLY public.settlement_payout
    ADD CONSTRAINT settlement_batch_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.psp_account(id);

ALTER TABLE ONLY public.settlement_payout
    ADD CONSTRAINT settlement_batch_inbox_id_fkey FOREIGN KEY (inbox_id) REFERENCES public.psp_inbox(id);

ALTER TABLE ONLY public.settlement_exception
    ADD CONSTRAINT settlement_exception_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.psp_account(id);

ALTER TABLE ONLY public.settlement_exception
    ADD CONSTRAINT settlement_exception_line_id_fkey FOREIGN KEY (line_id) REFERENCES public.settlement_line(id);

ALTER TABLE ONLY public.settlement_exception_resolved
    ADD CONSTRAINT settlement_exception_resolved_exception_id_fkey FOREIGN KEY (exception_id) REFERENCES public.settlement_exception(id);

ALTER TABLE ONLY public.settlement_line
    ADD CONSTRAINT settlement_line_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.psp_account(id);

ALTER TABLE ONLY public.settlement_line
    ADD CONSTRAINT settlement_line_attempt_id_fkey FOREIGN KEY (attempt_id) REFERENCES public.payment_attempt(id);

ALTER TABLE ONLY public.settlement_payout_note
    ADD CONSTRAINT settlement_payout_note_payout_id_fkey FOREIGN KEY (payout_id) REFERENCES public.settlement_payout(id);

ALTER TABLE ONLY public.shipment
    ADD CONSTRAINT shipment_carrier_account_id_fkey FOREIGN KEY (carrier_account_id) REFERENCES public.carrier_account(id);

ALTER TABLE ONLY public.shipment_customs_line
    ADD CONSTRAINT shipment_customs_line_shipment_id_fkey FOREIGN KEY (shipment_id) REFERENCES public.shipment(id);

ALTER TABLE ONLY public.shipment_document
    ADD CONSTRAINT shipment_document_shipment_id_fkey FOREIGN KEY (shipment_id) REFERENCES public.shipment(id);

ALTER TABLE ONLY public.shipment
    ADD CONSTRAINT shipment_market_load_id_fkey FOREIGN KEY (market_load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.shipment
    ADD CONSTRAINT shipment_order_id_fkey FOREIGN KEY (order_id) REFERENCES public.order_(id);

ALTER TABLE ONLY public.shipment
    ADD CONSTRAINT shipment_receiver_address_id_fkey FOREIGN KEY (receiver_address_id) REFERENCES public.checkout_address(id);

ALTER TABLE ONLY public.shipment
    ADD CONSTRAINT shipment_ship_from_id_fkey FOREIGN KEY (ship_from_id) REFERENCES public.merchant_ship_from(id);

ALTER TABLE ONLY public.shipping_price_lookup
    ADD CONSTRAINT shipping_price_lookup_carrier_fkey FOREIGN KEY (carrier) REFERENCES public.carrier_account(carrier);

ALTER TABLE ONLY public.shipping_price_lookup
    ADD CONSTRAINT shipping_price_lookup_own_load_id_fkey FOREIGN KEY (own_load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.shipping_price_part
    ADD CONSTRAINT shipping_price_part_lookup_id_fkey FOREIGN KEY (lookup_id) REFERENCES public.shipping_price_lookup(id);

ALTER TABLE ONLY public.shipping_route
    ADD CONSTRAINT shipping_route_load_id_country_iso2_fkey FOREIGN KEY (load_id, country_iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.shipping_route
    ADD CONSTRAINT shipping_route_load_id_group_code_fkey FOREIGN KEY (load_id, group_code) REFERENCES public.market_group(load_id, code);

ALTER TABLE ONLY public.shipping_route
    ADD CONSTRAINT shipping_route_load_id_rate_card_fkey FOREIGN KEY (load_id, rate_card) REFERENCES public.rate_card(load_id, code);

ALTER TABLE ONLY public.shipping_route
    ADD CONSTRAINT shipping_route_load_id_service_fkey FOREIGN KEY (load_id, service) REFERENCES public.shipping_service(load_id, code);

ALTER TABLE ONLY public.shipping_service
    ADD CONSTRAINT shipping_service_load_id_fkey FOREIGN KEY (load_id) REFERENCES public.market_load(id);

ALTER TABLE ONLY public.shipping_service
    ADD CONSTRAINT shipping_service_load_id_origin_iso2_fkey FOREIGN KEY (load_id, origin_iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.shipping_surcharge
    ADD CONSTRAINT shipping_surcharge_load_id_rate_card_fkey FOREIGN KEY (load_id, rate_card) REFERENCES public.rate_card(load_id, code);

ALTER TABLE ONLY public.shipping_surcharge
    ADD CONSTRAINT shipping_surcharge_load_id_service_fkey FOREIGN KEY (load_id, service) REFERENCES public.shipping_service(load_id, code);

ALTER TABLE ONLY public.shipping_transit
    ADD CONSTRAINT shipping_transit_load_id_country_iso2_fkey FOREIGN KEY (load_id, country_iso2) REFERENCES public.market_country(load_id, iso2);

ALTER TABLE ONLY public.shipping_transit
    ADD CONSTRAINT shipping_transit_load_id_group_code_fkey FOREIGN KEY (load_id, group_code) REFERENCES public.market_group(load_id, code);

ALTER TABLE ONLY public.shipping_transit
    ADD CONSTRAINT shipping_transit_load_id_service_fkey FOREIGN KEY (load_id, service) REFERENCES public.shipping_service(load_id, code);

ALTER TABLE ONLY public.sku_classification
    ADD CONSTRAINT sku_classification_merchant_id_fkey FOREIGN KEY (merchant_id) REFERENCES public.merchant(id);

CREATE FUNCTION public.checkout_refusals_append_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END $$;

CREATE FUNCTION public.checkout_session_line_append_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION 'checkout_session_line is append-only';
END $$;

CREATE FUNCTION public.ledger_check_entry(checked_entry uuid) RETURNS void
    LANGUAGE plpgsql
    AS $$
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

CREATE FUNCTION public.ledger_check_entry_row() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  PERFORM ledger_check_entry(NEW.id);
  RETURN NULL;
END $$;

CREATE FUNCTION public.ledger_check_line_row() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  PERFORM ledger_check_entry(NEW.entry_id);
  RETURN NULL;
END $$;

CREATE FUNCTION public.ledger_refuse_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP;
END $$;

CREATE FUNCTION public.market_refuse_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP;
END $$;

CREATE FUNCTION public.outbox_delivery_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'outbox_delivery rows are never deleted';
  END IF;
  IF OLD.handled_at IS NOT NULL THEN
    RAISE EXCEPTION 'delivery % to % is already handled',
      OLD.message_id, OLD.consumer;
  END IF;
  IF NEW.message_id <> OLD.message_id OR NEW.consumer <> OLD.consumer
     OR NEW.aggregate_type <> OLD.aggregate_type
     OR NEW.aggregate_id <> OLD.aggregate_id OR NEW.seq <> OLD.seq THEN
    RAISE EXCEPTION 'delivery % to %: identity columns are fixed',
      OLD.message_id, OLD.consumer;
  END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION public.outbox_delivery_notify() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  PERFORM pg_notify('outbox_delivery', '');
  RETURN NULL;
END $$;

CREATE FUNCTION public.quote_flow_append_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END $$;

CREATE FUNCTION public.refuse_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP;
END $$;

CREATE TRIGGER bank_entry_append_only BEFORE DELETE OR UPDATE ON public.bank_entry FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER bank_entry_note_append_only BEFORE DELETE OR UPDATE ON public.bank_entry_note FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER bank_inbox_append_only BEFORE DELETE OR UPDATE ON public.bank_inbox FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER bank_match_append_only BEFORE DELETE OR UPDATE ON public.bank_match FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER carrier_event_unmatched_append_only BEFORE DELETE OR UPDATE ON public.carrier_event_unmatched FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER carrier_inbox_append_only BEFORE DELETE OR UPDATE ON public.carrier_inbox FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER checkout_address_append_only BEFORE DELETE OR UPDATE ON public.checkout_address FOR EACH ROW EXECUTE FUNCTION public.quote_flow_append_only();

CREATE TRIGGER checkout_session_line_append_only BEFORE DELETE OR UPDATE ON public.checkout_session_line FOR EACH ROW EXECUTE FUNCTION public.checkout_session_line_append_only();

CREATE TRIGGER duty_answer_append_only BEFORE DELETE OR UPDATE ON public.duty_answer FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER duty_source_append_only BEFORE DELETE OR UPDATE ON public.duty_source FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER echo_inbox_append_only BEFORE DELETE OR UPDATE ON public.echo_inbox FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER echo_job_event_append_only BEFORE DELETE OR UPDATE ON public.echo_job_event FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER fee_rule_append_only BEFORE DELETE OR UPDATE ON public.fee_rule FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER hs_rate_append_only BEFORE DELETE OR UPDATE ON public.hs_rate FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER inbox_append_only BEFORE DELETE OR UPDATE ON public.inbox FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER invoice_append_only BEFORE DELETE OR UPDATE ON public.invoice FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER invoice_line_append_only BEFORE DELETE OR UPDATE ON public.invoice_line FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER journal_entry_append_only BEFORE DELETE OR UPDATE ON public.journal_entry FOR EACH ROW EXECUTE FUNCTION public.ledger_refuse_change();

CREATE CONSTRAINT TRIGGER journal_entry_balanced AFTER INSERT ON public.journal_entry DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.ledger_check_entry_row();

CREATE TRIGGER journal_line_append_only BEFORE DELETE OR UPDATE ON public.journal_line FOR EACH ROW EXECUTE FUNCTION public.ledger_refuse_change();

CREATE CONSTRAINT TRIGGER journal_line_balanced AFTER INSERT ON public.journal_line DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.ledger_check_line_row();

CREATE TRIGGER landed_rate_append_only BEFORE DELETE OR UPDATE ON public.landed_rate FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER market_category_append_only BEFORE DELETE OR UPDATE ON public.market_category FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER market_country_append_only BEFORE DELETE OR UPDATE ON public.market_country FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER market_fx_rate_append_only BEFORE DELETE OR UPDATE ON public.market_fx_rate FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER market_group_append_only BEFORE DELETE OR UPDATE ON public.market_group FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER market_group_member_append_only BEFORE DELETE OR UPDATE ON public.market_group_member FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER market_load_append_only BEFORE DELETE OR UPDATE ON public.market_load FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER market_registration_append_only BEFORE DELETE OR UPDATE ON public.market_registration FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER merchant_kyb_change_append_only BEFORE DELETE OR UPDATE ON public.merchant_kyb_change FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER merchant_ship_from_append_only BEFORE DELETE OR UPDATE ON public.merchant_ship_from FOR EACH ROW EXECUTE FUNCTION public.checkout_refusals_append_only();

CREATE TRIGGER order_append_only BEFORE DELETE OR UPDATE ON public.order_ FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER outbox_append_only BEFORE DELETE OR UPDATE ON public.outbox FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER outbox_delivery_guarded BEFORE DELETE OR UPDATE ON public.outbox_delivery FOR EACH ROW EXECUTE FUNCTION public.outbox_delivery_guard();

CREATE TRIGGER outbox_delivery_inserted AFTER INSERT ON public.outbox_delivery FOR EACH STATEMENT EXECUTE FUNCTION public.outbox_delivery_notify();

CREATE TRIGGER payment_event_append_only BEFORE DELETE OR UPDATE ON public.payment_event FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER psp_event_unmatched_append_only BEFORE DELETE OR UPDATE ON public.psp_event_unmatched FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER psp_inbox_append_only BEFORE DELETE OR UPDATE ON public.psp_inbox FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER psp_route_append_only BEFORE DELETE OR UPDATE ON public.psp_route FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER quote_append_only BEFORE DELETE OR UPDATE ON public.quote FOR EACH ROW EXECUTE FUNCTION public.quote_flow_append_only();

CREATE TRIGGER quote_input_append_only BEFORE DELETE OR UPDATE ON public.quote_input FOR EACH ROW EXECUTE FUNCTION public.quote_flow_append_only();

CREATE TRIGGER quote_not_offered_append_only BEFORE DELETE OR UPDATE ON public.quote_not_offered FOR EACH ROW EXECUTE FUNCTION public.quote_flow_append_only();

CREATE TRIGGER quote_option_append_only BEFORE DELETE OR UPDATE ON public.quote_option FOR EACH ROW EXECUTE FUNCTION public.quote_flow_append_only();

CREATE TRIGGER quote_part_append_only BEFORE DELETE OR UPDATE ON public.quote_part FOR EACH ROW EXECUTE FUNCTION public.quote_flow_append_only();

CREATE TRIGGER quote_placeholder_append_only BEFORE DELETE OR UPDATE ON public.quote_placeholder FOR EACH ROW EXECUTE FUNCTION public.quote_flow_append_only();

CREATE TRIGGER quote_wait_append_only BEFORE DELETE OR UPDATE ON public.quote_wait FOR EACH ROW EXECUTE FUNCTION public.quote_flow_append_only();

CREATE TRIGGER rate_card_append_only BEFORE DELETE OR UPDATE ON public.rate_card FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER rate_card_rate_append_only BEFORE DELETE OR UPDATE ON public.rate_card_rate FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER rate_card_zone_append_only BEFORE DELETE OR UPDATE ON public.rate_card_zone FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER service_restriction_append_only BEFORE DELETE OR UPDATE ON public.service_restriction FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER settlement_exception_append_only BEFORE DELETE OR UPDATE ON public.settlement_exception FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER settlement_exception_resolved_append_only BEFORE DELETE OR UPDATE ON public.settlement_exception_resolved FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER settlement_payout_note_append_only BEFORE DELETE OR UPDATE ON public.settlement_payout_note FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER shipment_customs_line_append_only BEFORE DELETE OR UPDATE ON public.shipment_customs_line FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER shipment_document_append_only BEFORE DELETE OR UPDATE ON public.shipment_document FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

CREATE TRIGGER shipping_price_part_append_only BEFORE DELETE OR UPDATE ON public.shipping_price_part FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER shipping_route_append_only BEFORE DELETE OR UPDATE ON public.shipping_route FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER shipping_service_append_only BEFORE DELETE OR UPDATE ON public.shipping_service FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER shipping_surcharge_append_only BEFORE DELETE OR UPDATE ON public.shipping_surcharge FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER shipping_transit_append_only BEFORE DELETE OR UPDATE ON public.shipping_transit FOR EACH ROW EXECUTE FUNCTION public.market_refuse_change();

CREATE TRIGGER sku_classification_append_only BEFORE DELETE OR UPDATE ON public.sku_classification FOR EACH ROW EXECUTE FUNCTION public.checkout_refusals_append_only();
