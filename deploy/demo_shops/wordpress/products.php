<?php
/** Puts the demo range into WooCommerce, loaded by `wp eval`. A product that is there is kept. */
declare(strict_types=1);

require_once '/opt/demo/shared/garment.php';
require_once ABSPATH . 'wp-admin/includes/image.php';

/** @param array<string, string> $colour */
function demo_image(string $sku, string $kind, array $colour, string $alt): int
{
    $file = wp_upload_dir()['path'] . '/' . strtolower($sku) . '.png';
    draw_garment($file, $kind, $colour['hex']);
    $id = wp_insert_attachment(['post_mime_type' => 'image/png', 'post_title' => $alt], $file);
    wp_update_attachment_metadata($id, wp_generate_attachment_metadata($id, $file));
    update_post_meta($id, '_wp_attachment_image_alt', $alt);
    return $id;
}

/** @param list<string> $options */
function demo_axis(string $name, array $options, int $position): WC_Product_Attribute
{
    $axis = new WC_Product_Attribute();
    $axis->set_name($name);
    $axis->set_options($options);
    $axis->set_position($position);
    $axis->set_visible(true);
    $axis->set_variation(true);
    return $axis;
}

$range = json_decode((string) file_get_contents('/opt/demo/shared/products.json'), true, 16, JSON_THROW_ON_ERROR);
foreach ($range as $item) {
    if (wc_get_product_id_by_sku($item['sku']) > 0) {
        continue;
    }
    $price = number_format($item['price_cents'] / 100, 2, '.', '');
    $sizes = $item['sizes'];
    $product = count($sizes) > 0 ? new WC_Product_Variable() : new WC_Product_Simple();
    $product->set_name($item['name']);
    $product->set_sku($item['sku']);
    $product->set_description($item['description']);
    $product->set_short_description($item['description']);
    $product->set_weight((string) $item['weight_g']);
    $first = $item['colours'][0];
    $product->set_image_id(demo_image($item['sku'], $item['kind'], $first, $item['name']));
    if (count($sizes) === 0) {
        $product->set_regular_price($price);
        $product->set_manage_stock(true);
        $product->set_stock_quantity($item['stock']);
        $product->save();
        continue;
    }
    $product->set_attributes([
        demo_axis('Colour', array_column($item['colours'], 'name'), 0),
        demo_axis('Size', $sizes, 1),
    ]);
    $productId = $product->save();
    foreach ($item['colours'] as $colour) {
        $label = $item['name'] . ', ' . $colour['name'];
        $image = demo_image($item['sku'] . '-' . $colour['code'], $item['kind'], $colour, $label);
        foreach ($sizes as $size) {
            $variation = new WC_Product_Variation();
            $variation->set_parent_id($productId);
            $variation->set_sku($item['sku'] . '-' . $colour['code'] . '-' . $size);
            $variation->set_attributes(['colour' => $colour['name'], 'size' => $size]);
            $variation->set_regular_price($price);
            $variation->set_manage_stock(true);
            $variation->set_stock_quantity($item['stock']);
            $variation->set_image_id($image);
            $variation->save();
        }
    }
    WC_Product_Variable::sync($productId);
}
