-- A line read before its match existed has a fact and no delivery, so nothing
-- would ever match it: one for each, due since the line was read. A file of its
-- own, as the one that adds the consumer's name may not use it.
INSERT INTO public.outbox_delivery
    (message_id, consumer, aggregate_type, aggregate_id, seq, not_before)
SELECT o.id, 'carrier_invoice_line_match', o.aggregate_type, o.aggregate_id, o.seq,
       o.created_at
FROM public.outbox o
WHERE o.message_type = 'carrier_invoice_line_received'
ORDER BY o.seq;
