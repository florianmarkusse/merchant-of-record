-- Every address a storefront has or had once it was live, so that none is ever given
-- to another merchant, and our example storefront (docs/design-storefront.md §6).

CREATE TABLE public.storefront_slug (
    slug text PRIMARY KEY,
    -- Deferred: a storefront and its first slug name each other.
    storefront_id uuid NOT NULL
        REFERENCES public.storefront (id) DEFERRABLE INITIALLY DEFERRED,
    live_at timestamp with time zone, -- when it first was; empty: free again once changed
    UNIQUE (storefront_id, slug),
    -- One label of a host name.
    CONSTRAINT storefront_slug_label_check
        CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$' AND length(slug) <= 63)
);

INSERT INTO public.storefront_slug (slug, storefront_id, live_at)
SELECT s.slug, s.id,
       (SELECT min(c.changed_at) FROM public.storefront_change c
        WHERE c.storefront_id = s.id AND c.state = 'live')
FROM public.storefront s;

ALTER TABLE public.storefront
    ADD CONSTRAINT storefront_slug_in_force
        FOREIGN KEY (id, slug) REFERENCES public.storefront_slug (storefront_id, slug),
    DROP CONSTRAINT storefront_slug_check, -- the new table's holds for it
    -- Ours, with made-up products: open without its token, and never live.
    ADD COLUMN example boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT storefront_example_check
        CHECK (NOT example OR state IN ('preview', 'closed'));
ALTER TABLE public.storefront ALTER COLUMN example DROP DEFAULT;
