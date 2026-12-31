<?php
declare(strict_types=1);

require_once __DIR__ . '/../src/VariantId.php';

use BorderTabby\WooCommerce\VariantId;

$failures = 0;

function check(bool $condition, string $label): void
{
    global $failures;
    if (!$condition) {
        fwrite(STDERR, "FAIL: {$label}\n");
        $failures++;
    }
}

// Simple product
check(VariantId::encode(42, 0, [], [], []) === '42', 'simple product id');

// Variable product with all attributes fixed on the variation
$axes = [
    ['slug' => 'pa_colour', 'name' => 'Colour'],
    ['slug' => 'size', 'name' => 'Size'],
];
check(
    VariantId::encode(
        10,
        19,
        $axes,
        ['pa_colour' => 'red', 'size' => 'M'],
        ['pa_colour' => 'Red', 'size' => 'M'],
    ) === '19',
    'fixed variation has bare id',
);

// Variable product with "any" attributes (must match mor.shops.woocommerce._sold_in_variations)
check(
    VariantId::encode(
        10,
        19,
        $axes,
        ['pa_colour' => '', 'size' => ''],
        ['pa_colour' => 'Sea &amp; sand', 'size' => 'M'],
    ) === '19&Colour=Sea%20%26%20sand&Size=M',
    'any variation encodes axis=option in product order with &amp; unescaped',
);

// Mixed: one fixed, one "any"
check(
    VariantId::encode(
        10,
        20,
        $axes,
        ['pa_colour' => 'red', 'size' => ''],
        ['pa_colour' => 'Red', 'size' => 'L'],
    ) === '20&Size=L',
    'mixed fixed and any variation',
);

// Decode round-trip
$decoded = VariantId::decode('19&Colour=Sea%20%26%20sand&Size=M');
check($decoded !== null && $decoded['id'] === 19, 'decode id');
check(
    $decoded !== null && $decoded['attributes'] === ['Colour' => 'Sea & sand', 'Size' => 'M'],
    'decode attributes',
);

check(VariantId::decode('42') === ['id' => 42, 'attributes' => []], 'decode simple id');
check(VariantId::decode('0') === null, 'decode rejects zero');
check(VariantId::decode('abc') === null, 'decode rejects non-numeric');
check(VariantId::decode('19&broken') === null, 'decode rejects missing =');
check(VariantId::decode('19&=val') === null, 'decode rejects empty name');

require __DIR__ . '/order_copies.php';

if ($failures > 0) {
    fwrite(STDERR, "{$failures} failure(s) in WooCommerce PHP tests\n");
    exit(1);
}
echo "OK: WooCommerce PHP tests passed\n";
