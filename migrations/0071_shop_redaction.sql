-- Deleting what we hold of a shop that asks for it (docs/design-storefront.md §9).

ALTER TYPE public.message_type ADD VALUE 'shop_uninstalled';
ALTER TYPE public.message_type ADD VALUE 'shop_redaction_asked';
ALTER TYPE public.consumer_name ADD VALUE 'shop_redact';

CREATE TYPE public.shop_redaction_end AS ENUM ('deleted', 'still_installed');

-- A shop asked us to delete its data. Not of a connection, as a shop that never opened
-- our app asks too.
CREATE TABLE public.shop_redaction (
    inbox_id uuid PRIMARY KEY REFERENCES public.shop_inbox (id),
    app_id uuid NOT NULL REFERENCES public.shop_app (id),
    shop_domain text NOT NULL,
    asked_at timestamp with time zone NOT NULL,
    ended public.shop_redaction_end,
    ended_at timestamp with time zone,
    CONSTRAINT shop_redaction_ended_check CHECK ((ended IS NULL) = (ended_at IS NULL))
);

CREATE INDEX shop_redaction_shop ON public.shop_redaction (app_id, shop_domain);

-- When its data was deleted, empty again once it connects.
ALTER TABLE public.shop_connection
    ADD COLUMN forgotten_at timestamp with time zone,
    ADD CONSTRAINT shop_connection_forgotten_check
        CHECK (forgotten_at IS NULL OR state = 'uninstalled');

-- Empty: deleted, or never kept as it is about a shop's customer.
ALTER TABLE public.shop_inbox ALTER COLUMN body DROP NOT NULL;
CREATE INDEX shop_inbox_shop ON public.shop_inbox (app_id, shop_domain);

-- Who made what a storefront sold, which its product no longer tells once deleted
-- (docs/merchant-contract.md, term 33). Empty on a line of the API.
ALTER TABLE public.checkout_session_line
    ADD COLUMN maker_id uuid REFERENCES public.maker (id);

-- What a deleted row is looked for in.
CREATE INDEX checkout_session_line_maker ON public.checkout_session_line (maker_id)
    WHERE maker_id IS NOT NULL;
CREATE INDEX checkout_session_line_classification
    ON public.checkout_session_line (classification_id);
CREATE INDEX sku_classification_decided_by
    ON public.sku_classification (product_classification_id)
    WHERE product_classification_id IS NOT NULL;
CREATE INDEX product_classification_suggestion_shown
    ON public.product_classification_suggestion (product_id, suggestion_id);
CREATE INDEX product_connection ON public.product (connection_id)
    WHERE connection_id IS NOT NULL;
CREATE INDEX product_maker ON public.product (maker_id) WHERE maker_id IS NOT NULL;

-- The shop is uninstalled and has asked, and we have not done it yet.
CREATE FUNCTION public.shop_is_being_deleted(connection uuid) RETURNS boolean
    LANGUAGE plpgsql STABLE
    AS $$
BEGIN
  RETURN EXISTS (
    SELECT 1 FROM public.shop_connection c
    JOIN public.shop_redaction r
      ON r.app_id = c.app_id AND r.shop_domain = c.shop_domain
    WHERE c.id = connection AND c.state = 'uninstalled' AND r.ended IS NULL
  );
END $$;

-- The append-only tables of a product.
CREATE FUNCTION public.refuse_change_but_of_deleted_shop() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF public.shop_is_being_deleted(
      (SELECT connection_id FROM public.product WHERE id = OLD.product_id)
    ) THEN
      RETURN OLD;
    END IF;
  END IF;
  RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP;
END $$;

DROP TRIGGER classification_suggestion_append_only ON public.classification_suggestion;
CREATE TRIGGER classification_suggestion_append_only BEFORE DELETE OR UPDATE ON public.classification_suggestion FOR EACH ROW EXECUTE FUNCTION public.refuse_change_but_of_deleted_shop();
DROP TRIGGER product_classification_append_only ON public.product_classification;
CREATE TRIGGER product_classification_append_only BEFORE DELETE OR UPDATE ON public.product_classification FOR EACH ROW EXECUTE FUNCTION public.refuse_change_but_of_deleted_shop();
DROP TRIGGER product_classification_suggestion_append_only ON public.product_classification_suggestion;
CREATE TRIGGER product_classification_suggestion_append_only BEFORE DELETE OR UPDATE ON public.product_classification_suggestion FOR EACH ROW EXECUTE FUNCTION public.refuse_change_but_of_deleted_shop();
DROP TRIGGER product_category_choice_append_only ON public.product_category_choice;
CREATE TRIGGER product_category_choice_append_only BEFORE DELETE OR UPDATE ON public.product_category_choice FOR EACH ROW EXECUTE FUNCTION public.refuse_change_but_of_deleted_shop();

-- A SKU's code goes with the shop it was decided for, or stays without its decision
-- where a checkout line names it.
CREATE FUNCTION public.sku_classification_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM public.shop_connection c
    WHERE c.merchant_id = OLD.merchant_id AND public.shop_is_being_deleted(c.id)
  ) THEN
    IF TG_OP = 'DELETE' THEN
      RETURN OLD;
    END IF;
    IF NEW.product_classification_id IS NULL
      AND to_jsonb(NEW) - 'product_classification_id'
        = to_jsonb(OLD) - 'product_classification_id'
    THEN
      RETURN NEW;
    END IF;
  END IF;
  RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP;
END $$;

DROP TRIGGER sku_classification_append_only ON public.sku_classification;
CREATE TRIGGER sku_classification_append_only BEFORE DELETE OR UPDATE ON public.sku_classification FOR EACH ROW EXECUTE FUNCTION public.sku_classification_guard();

-- What a merchant entered in our app goes with its last shop, and stays while it has
-- another shop or any product.
CREATE FUNCTION public.merchant_is_being_forgotten(merchant uuid) RETURNS boolean
    LANGUAGE plpgsql STABLE
    AS $$
BEGIN
  RETURN EXISTS (
    SELECT 1 FROM public.shop_connection c
    WHERE c.merchant_id = merchant AND public.shop_is_being_deleted(c.id)
  ) AND NOT EXISTS (
    SELECT 1 FROM public.shop_connection c
    WHERE c.merchant_id = merchant AND c.forgotten_at IS NULL
      AND NOT public.shop_is_being_deleted(c.id)
  ) AND NOT EXISTS (
    SELECT 1 FROM public.product p WHERE p.merchant_id = merchant
  );
END $$;

CREATE FUNCTION public.refuse_change_but_of_forgotten_merchant() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF public.merchant_is_being_forgotten(OLD.merchant_id) THEN
      RETURN OLD;
    END IF;
  END IF;
  RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP;
END $$;

DROP TRIGGER maker_append_only ON public.maker;
CREATE TRIGGER maker_append_only BEFORE DELETE OR UPDATE ON public.maker FOR EACH ROW EXECUTE FUNCTION public.refuse_change_but_of_forgotten_merchant();
DROP TRIGGER merchant_box_set_append_only ON public.merchant_box_set;
CREATE TRIGGER merchant_box_set_append_only BEFORE DELETE OR UPDATE ON public.merchant_box_set FOR EACH ROW EXECUTE FUNCTION public.refuse_change_but_of_forgotten_merchant();

CREATE FUNCTION public.merchant_box_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF public.merchant_is_being_forgotten(
      (SELECT merchant_id FROM public.merchant_box_set WHERE id = OLD.box_set_id)
    ) THEN
      RETURN OLD;
    END IF;
  END IF;
  RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP;
END $$;

DROP TRIGGER merchant_box_append_only ON public.merchant_box;
CREATE TRIGGER merchant_box_append_only BEFORE DELETE OR UPDATE ON public.merchant_box FOR EACH ROW EXECUTE FUNCTION public.merchant_box_guard();

-- Of a webhook only the body goes, also of one that came after the deletion.
CREATE FUNCTION public.shop_inbox_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.body IS NULL
      AND to_jsonb(NEW) - 'body' = to_jsonb(OLD) - 'body'
      AND EXISTS (
        SELECT 1 FROM public.shop_redaction r
        WHERE r.app_id = OLD.app_id AND r.shop_domain = OLD.shop_domain
          AND r.ended IS DISTINCT FROM 'still_installed'
      )
      AND NOT EXISTS (
        SELECT 1 FROM public.shop_connection c
        WHERE c.app_id = OLD.app_id AND c.shop_domain = OLD.shop_domain
          AND c.state <> 'uninstalled'
      )
    THEN
      RETURN NEW;
    END IF;
  END IF;
  RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP;
END $$;

DROP TRIGGER shop_inbox_append_only ON public.shop_inbox;
CREATE TRIGGER shop_inbox_append_only BEFORE DELETE OR UPDATE ON public.shop_inbox FOR EACH ROW EXECUTE FUNCTION public.shop_inbox_guard();
