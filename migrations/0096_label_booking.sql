-- When the label of an order kept in its shop too is booked (docs/design-in-shop.md §4).

ALTER TYPE public.message_type ADD VALUE 'order_copy_made';
ALTER TYPE public.consumer_name ADD VALUE 'order_confirm_taken';

CREATE TYPE public.label_booking AS ENUM ('once_confirmed', 'once_taken');

ALTER TABLE public.shop_order_setting
    ADD COLUMN label_booking public.label_booking NOT NULL DEFAULT 'once_confirmed',
    ADD CONSTRAINT shop_order_setting_label_check
        CHECK (copies OR label_booking = 'once_confirmed');
ALTER TABLE public.shop_order_setting ALTER COLUMN label_booking DROP DEFAULT;

-- `label_booking`: as the shop had it set when the order was made. `had_too_few`: the
-- shop once made none for that reason, so its count is less than what its merchant sent.
ALTER TABLE public.order_copy
    ADD COLUMN label_booking public.label_booking NOT NULL DEFAULT 'once_confirmed',
    ADD COLUMN had_too_few boolean NOT NULL DEFAULT false;
ALTER TABLE public.order_copy
    ALTER COLUMN label_booking DROP DEFAULT,
    ALTER COLUMN had_too_few DROP DEFAULT;

WITH lacking AS (
    SELECT id FROM public.order_copy WHERE state = 'not_taken' ORDER BY id FOR UPDATE
)
UPDATE public.order_copy c SET had_too_few = true FROM lacking WHERE c.id = lacking.id;
