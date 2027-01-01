-- Our checkout inside a shop's own page (docs/design-in-shop.md §2).

-- The one origin that may frame this checkout: that of the cart's address in the shop's
-- signed request. Null for any other checkout, which nobody may frame.
ALTER TABLE public.checkout_session
    ADD COLUMN framed_by text,
    ADD CONSTRAINT checkout_session_framed_by_check
        CHECK (framed_by IS NULL OR connection_id IS NOT NULL);

-- What a buyer had typed in the shop's own form, as the shop sent it: it may be
-- incomplete, or not fit the country. Written with its checkout and never changed.
CREATE TABLE public.checkout_details (
    session_id uuid PRIMARY KEY REFERENCES public.checkout_session (id),
    name text,
    email text,
    phone text,
    line1 text,
    line2 text,
    city text,
    region text,
    postcode text,
    created_at timestamp with time zone NOT NULL
);
CREATE TRIGGER checkout_details_unchanged BEFORE UPDATE ON public.checkout_details FOR EACH ROW EXECUTE FUNCTION public.refuse_change();
