-- Orders our app makes in a fake shop (docs/design-in-shop.md §4).

ALTER TYPE fake_vendor.shop_fault_operation ADD VALUE 'orders';

ALTER TABLE fake_vendor.shop_fake_shop ADD COLUMN write_key text;

-- `keyed`: the shop keeps one order per reference, and `once` makes that hold.
CREATE TABLE fake_vendor.shop_fake_order (
    id text PRIMARY KEY,
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    shop text NOT NULL,
    reference text NOT NULL,
    keyed boolean NOT NULL,
    took_stock boolean NOT NULL,
    cancelled boolean NOT NULL,
    put_back boolean NOT NULL,
    body text NOT NULL,
    FOREIGN KEY (flavour, app, shop)
        REFERENCES fake_vendor.shop_fake_shop (flavour, app, shop)
);

CREATE UNIQUE INDEX shop_fake_order_once
    ON fake_vendor.shop_fake_order (flavour, app, shop, reference) WHERE keyed;

-- What each took of what the shop counts.
CREATE TABLE fake_vendor.shop_fake_order_taking (
    order_id text NOT NULL REFERENCES fake_vendor.shop_fake_order (id),
    item text NOT NULL,
    quantity integer NOT NULL CHECK (quantity >= 1),
    PRIMARY KEY (order_id, item)
);
