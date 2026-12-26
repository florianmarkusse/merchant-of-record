-- The export declaration of the parcel a return brings back, as its shipper names it.

ALTER TABLE fake_vendor.carrier_shipment ADD COLUMN original_export_declaration_no text;
