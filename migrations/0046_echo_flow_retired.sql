-- The echo flow is retired (docs/design-messaging.md §9): the shipments run on
-- the machinery it proved. Its facts stay in the outbox as history, and so do its
-- values in aggregate_type, consumer_name and message_type, which PostgreSQL
-- cannot drop (`retired` in mor.db.enums).

-- Its accounts were all fakes, so what is still to be delivered is owed to
-- nobody. A worker cannot read a consumer the code no longer names. Closed as of when it was due.
WITH undelivered AS (
    SELECT d.message_id, d.consumer
    FROM public.outbox_delivery d
    WHERE d.handled_at IS NULL
      AND d.consumer IN ('echo_send', 'echo_inbox_decode', 'echo_event_apply',
                         'echo_tracking_start', 'echo_poll', 'echo_report_fetch')
    ORDER BY d.message_id, d.consumer
    FOR UPDATE OF d
)
UPDATE public.outbox_delivery d
SET handled_at = d.not_before, last_error = 'not run: the echo flow is retired'
FROM undelivered u
WHERE u.message_id = d.message_id AND u.consumer = d.consumer;

DROP TABLE
    public.echo_request,
    public.echo_job_milestone,
    public.echo_job_event,
    public.echo_job,
    public.echo_inbox,
    public.echo_report_cursor,
    public.echo_account;

DROP TYPE
    public.echo_event_kind,
    public.echo_event_mode,
    public.echo_event_source,
    public.echo_job_state,
    public.echo_operation,
    public.echo_provider,
    public.echo_vendor_status;
