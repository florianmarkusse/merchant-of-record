-- A checkout that ended before its details were ever erased has no fact that says when:
-- one for each, due 7 days after it ended. A file of its own, as the one that adds the
-- names may not use them. A checkout that got its own fact meanwhile has two, and the
-- second finds nothing to do. One at a time, as each takes the next `seq`.
DO $$
DECLARE
  ended record;
  due record;
BEGIN
  FOR ended IN
    SELECT o.aggregate_id AS session_id, max(o.created_at) AS ended_at
    FROM public.outbox o
    WHERE o.message_type IN ('checkout_session_expired', 'checkout_session_completed')
    GROUP BY o.aggregate_id
    ORDER BY o.aggregate_id
  LOOP
    INSERT INTO public.outbox
        (id, aggregate_type, aggregate_id, message_type, schema_version, payload,
         created_at, actor_kind, actor_id)
    VALUES (uuidv7(), 'checkout_session', ended.session_id,
            'checkout_details_erasure_due', 1,
            jsonb_build_object('checkout_session_id', ended.session_id), now(), 'system',
            'details_erasure')
    RETURNING id, seq INTO due;
    INSERT INTO public.outbox_delivery
        (message_id, consumer, aggregate_type, aggregate_id, seq, not_before)
    VALUES (due.id, 'checkout_details_erase', 'checkout_session', ended.session_id,
            due.seq, ended.ended_at + interval '7 days');
  END LOOP;
END $$;
