ALTER TABLE fake_vendor.shop_fake_product ADD COLUMN shared_stock integer CHECK (shared_stock >= 0);
