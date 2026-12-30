<?php
declare(strict_types=1);

namespace BorderTabby\WooCommerce;

/**
 * Encodes and decodes WooCommerce variant ids to match mor.shops.woocommerce
 * (docs/design-storefront.md §12):
 * - Simple product: "<product_id>"
 * - Variable product: "<variation_id>" plus "&<Axis>=<Option>" in the product's
 *   attribute order for each attribute left open ("any") on the variation.
 */
final class VariantId
{
    /**
     * Normalizes an attribute name or option text the same way mor.shops.woocommerce._words does.
     */
    public static function words(string $value): string
    {
        $decoded = html_entity_decode($value, ENT_QUOTES | ENT_HTML5, 'UTF-8');
        $collapsed = preg_replace('/[\x00-\x1f\x7f]+/', ' ', $decoded);
        return trim($collapsed ?? $decoded);
    }

    /**
     * Encodes a cart item into BorderTabby's ShopVariantId.
     *
     * @param list<array{slug: string, name: string}> $axes
     *        Product variation attributes in the product's own order.
     * @param array<string, string> $variationFixed
     *        Map of attribute slug -> fixed value on the variation (empty string = "any").
     * @param array<string, string> $selected
     *        Map of attribute slug -> chosen option display name (already unescaped/resolved).
     */
    public static function encode(
        int $productId,
        int $variationId,
        array $axes,
        array $variationFixed,
        array $selected,
    ): string {
        if ($variationId <= 0) {
            return (string) $productId;
        }
        $parts = [(string) $variationId];
        foreach ($axes as $axis) {
            $slug = $axis['slug'];
            $fixed = $variationFixed[$slug] ?? '';
            if ($fixed !== '') {
                continue;
            }
            $chosen = $selected[$slug] ?? '';
            if ($chosen === '') {
                continue;
            }
            $parts[] = rawurlencode(self::words($axis['name'])) . '=' . rawurlencode(self::words($chosen));
        }
        return implode('&', $parts);
    }

    /**
     * Decodes a ShopVariantId back into its WooCommerce post id and any chosen attributes.
     *
     * @return array{id: int, attributes: array<string, string>}|null
     */
    public static function decode(string $variantId): ?array
    {
        $parts = explode('&', $variantId);
        $rawId = $parts[0] ?? '';
        if (!preg_match('/^[1-9][0-9]*$/', $rawId)) {
            return null;
        }
        $attributes = [];
        $count = count($parts);
        for ($i = 1; $i < $count; $i++) {
            $eq = strpos($parts[$i], '=');
            if ($eq === false || $eq === 0) {
                return null;
            }
            $name = rawurldecode(substr($parts[$i], 0, $eq));
            $value = rawurldecode(substr($parts[$i], $eq + 1));
            if ($name === '' || $value === '') {
                return null;
            }
            $attributes[$name] = $value;
        }
        return ['id' => (int) $rawId, 'attributes' => $attributes];
    }
}
