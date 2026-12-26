-- The fake shop platform (docs/design-storefront.md §10): apps, the shops that have
-- them, the tokens it gave out, and the webhooks it sent or still holds.

CREATE TYPE fake_vendor.shop_flavour AS ENUM ('signed', 'rotating', 'strict');
CREATE TYPE fake_vendor.shop_fault_kind AS ENUM ('fail_500', 'timeout_after_work');
CREATE TYPE fake_vendor.shop_fault_operation AS ENUM ('token', 'shop', 'products');
CREATE TYPE fake_vendor.shop_push AS ENUM ('held', 'delivered', 'failed');

CREATE TABLE fake_vendor.shop_fake_app (
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    client text NOT NULL,
    client_secret text NOT NULL,
    public_key text,
    webhook_url text NOT NULL,
    PRIMARY KEY (flavour, app),
    CHECK ((public_key IS NOT NULL) = (flavour = 'signed'))
);

-- `install` counts how often the shop installed the app: a token is good for one.
CREATE TABLE fake_vendor.shop_fake_shop (
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    shop text NOT NULL,
    name text NOT NULL,
    country text NOT NULL,
    installed boolean NOT NULL,
    install integer NOT NULL CHECK (install >= 1),
    PRIMARY KEY (flavour, app, shop),
    FOREIGN KEY (flavour, app) REFERENCES fake_vendor.shop_fake_app (flavour, app)
);

CREATE TABLE fake_vendor.shop_fake_access (
    token text PRIMARY KEY,
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    shop text NOT NULL,
    install integer NOT NULL,
    ends_at timestamp with time zone NOT NULL,
    FOREIGN KEY (flavour, app, shop)
        REFERENCES fake_vendor.shop_fake_shop (flavour, app, shop)
);

-- `follows` is the refresh token this one was given for; none for a session's.
CREATE TABLE fake_vendor.shop_fake_refresh (
    token text PRIMARY KEY,
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    shop text NOT NULL,
    install integer NOT NULL,
    follows text REFERENCES fake_vendor.shop_fake_refresh (token),
    ended boolean NOT NULL,
    FOREIGN KEY (flavour, app, shop)
        REFERENCES fake_vendor.shop_fake_shop (flavour, app, shop)
);

-- A signed request is taken once.
CREATE TABLE fake_vendor.shop_fake_assertion (
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    jti text NOT NULL,
    PRIMARY KEY (flavour, app, jti)
);

CREATE TABLE fake_vendor.shop_fake_product (
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    shop text NOT NULL,
    product text NOT NULL,
    version integer NOT NULL CHECK (version >= 1),
    title text NOT NULL,
    description text NOT NULL,
    product_type text NOT NULL,
    active boolean NOT NULL,
    PRIMARY KEY (flavour, app, shop, product),
    FOREIGN KEY (flavour, app, shop)
        REFERENCES fake_vendor.shop_fake_shop (flavour, app, shop)
);

CREATE TABLE fake_vendor.shop_fake_variant (
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    shop text NOT NULL,
    product text NOT NULL,
    variant text NOT NULL,
    title text NOT NULL,
    sku text,
    price_minor bigint NOT NULL CHECK (price_minor >= 0),
    currency character(3) NOT NULL,
    weight_g integer CHECK (weight_g > 0),
    stock integer NOT NULL,
    PRIMARY KEY (flavour, app, shop, variant),
    FOREIGN KEY (flavour, app, shop, product)
        REFERENCES fake_vendor.shop_fake_product (flavour, app, shop, product)
);

CREATE TABLE fake_vendor.shop_fake_webhook (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    flavour fake_vendor.shop_flavour NOT NULL,
    app text NOT NULL,
    shop text NOT NULL,
    about text NOT NULL,
    body text NOT NULL,
    push fake_vendor.shop_push NOT NULL,
    FOREIGN KEY (flavour, app, shop)
        REFERENCES fake_vendor.shop_fake_shop (flavour, app, shop)
);

CREATE TABLE fake_vendor.shop_fake_fault (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fault fake_vendor.shop_fault_kind NOT NULL,
    operation fake_vendor.shop_fault_operation NOT NULL
);
