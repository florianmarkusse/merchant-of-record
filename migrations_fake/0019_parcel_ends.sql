-- A parcel the fake carrier destroys, as it could not deliver it, and one it reports
-- lost and then delivers.

ALTER TYPE fake_vendor.carrier_script ADD VALUE 'destroyed';
ALTER TYPE fake_vendor.carrier_script ADD VALUE 'found';
