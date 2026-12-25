-- The fake echo vendor goes with the echo flow (docs/design-messaging.md §9).

DROP TABLE
    fake_vendor.echo_event,
    fake_vendor.echo_fault,
    fake_vendor.echo_report,
    fake_vendor.echo_webhook,
    fake_vendor.echo;

DROP TYPE
    fake_vendor.echo_event_kind,
    fake_vendor.echo_fault_kind,
    fake_vendor.echo_fault_operation,
    fake_vendor.echo_flavour,
    fake_vendor.echo_push_state,
    fake_vendor.echo_state,
    fake_vendor.echo_webhook_payload;
