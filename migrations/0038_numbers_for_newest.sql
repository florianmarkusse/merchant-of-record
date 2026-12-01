-- What "newest" means is a number, given under the lock of what it counts
-- in (docs/plan-conventions.md, step 4a). A uuid7's order is the order of
-- each process's clock, and two made from one moment sort by chance.
-- Existing rows are numbered in the order their ids had.

-- A session's payment attempts, under the session's row lock.
ALTER TABLE payment_attempt ADD COLUMN number int CHECK (number >= 1);
UPDATE payment_attempt a
SET number = n.number
FROM (SELECT id, row_number() OVER (PARTITION BY session_id ORDER BY id) AS number
      FROM payment_attempt) n
WHERE n.id = a.id;
ALTER TABLE payment_attempt
  ALTER COLUMN number SET NOT NULL,
  ADD UNIQUE (session_id, number);
DROP INDEX payment_attempt_by_session;

-- The market loads, under the load's advisory lock.
ALTER TABLE market_load ADD COLUMN number int CHECK (number >= 1);
ALTER TABLE market_load DISABLE TRIGGER market_load_append_only;
UPDATE market_load l
SET number = n.number
FROM (SELECT id, row_number() OVER (ORDER BY id) AS number FROM market_load) n
WHERE n.id = l.id;
ALTER TABLE market_load ENABLE TRIGGER market_load_append_only;
ALTER TABLE market_load
  ALTER COLUMN number SET NOT NULL,
  ADD UNIQUE (number);

-- A merchant's classifications of one SKU, under the merchant's row lock.
ALTER TABLE sku_classification ADD COLUMN number int CHECK (number >= 1);
ALTER TABLE sku_classification DISABLE TRIGGER sku_classification_append_only;
UPDATE sku_classification c
SET number = n.number
FROM (SELECT id,
             row_number() OVER (PARTITION BY merchant_id, merchant_sku ORDER BY id)
               AS number
      FROM sku_classification) n
WHERE n.id = c.id;
ALTER TABLE sku_classification ENABLE TRIGGER sku_classification_append_only;
ALTER TABLE sku_classification
  ALTER COLUMN number SET NOT NULL,
  ADD UNIQUE (merchant_id, merchant_sku, number);
DROP INDEX sku_classification_in_force;

-- A merchant's ship-from addresses, under the merchant's row lock.
ALTER TABLE merchant_ship_from ADD COLUMN number int CHECK (number >= 1);
ALTER TABLE merchant_ship_from DISABLE TRIGGER merchant_ship_from_append_only;
UPDATE merchant_ship_from f
SET number = n.number
FROM (SELECT id, row_number() OVER (PARTITION BY merchant_id ORDER BY id) AS number
      FROM merchant_ship_from) n
WHERE n.id = f.id;
ALTER TABLE merchant_ship_from ENABLE TRIGGER merchant_ship_from_append_only;
ALTER TABLE merchant_ship_from
  ALTER COLUMN number SET NOT NULL,
  ADD UNIQUE (merchant_id, number);
DROP INDEX merchant_ship_from_in_force;

-- The PSP routes, under the routes' advisory lock.
ALTER TABLE psp_route ADD COLUMN number int CHECK (number >= 1);
ALTER TABLE psp_route DISABLE TRIGGER psp_route_append_only;
UPDATE psp_route r
SET number = n.number
FROM (SELECT id, row_number() OVER (ORDER BY id) AS number FROM psp_route) n
WHERE n.id = r.id;
ALTER TABLE psp_route ENABLE TRIGGER psp_route_append_only;
ALTER TABLE psp_route
  ALTER COLUMN number SET NOT NULL,
  ADD UNIQUE (number);

-- A question's price lookups. No lock: at most one is open at a time
-- (shipping_price_one_open), and a number taken meanwhile refuses the
-- insert.
ALTER TABLE shipping_price_lookup ADD COLUMN number int CHECK (number >= 1);
UPDATE shipping_price_lookup l
SET number = n.number
FROM (SELECT id,
             row_number() OVER (
               PARTITION BY carrier, service, origin, destination, weight_g,
                            length_mm, width_mm, height_mm
               ORDER BY id
             ) AS number
      FROM shipping_price_lookup) n
WHERE n.id = l.id;
ALTER TABLE shipping_price_lookup
  ALTER COLUMN number SET NOT NULL,
  ADD UNIQUE (carrier, service, origin, destination, weight_g, length_mm,
              width_mm, height_mm, number);
DROP INDEX shipping_price_by_combination;
