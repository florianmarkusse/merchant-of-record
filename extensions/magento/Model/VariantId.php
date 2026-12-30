<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Model;

/**
 * Encodes and decodes Magento 2 variant IDs matching `mor.shops.magento`:
 * - Standalone simple product: "{entity_id}" (e.g. "42")
 * - Configurable child product: "{parent_entity_id}-{child_entity_id}" (e.g. "20-21")
 *
 * In both cases the physical good whose stock is tracked is `product_id` (the simple product).
 */
final class VariantId
{
    public static function encode(int $productId, ?int $childProductId = null): string
    {
        if ($childProductId !== null && $childProductId > 0) {
            return $productId . '-' . $childProductId;
        }
        return (string) $productId;
    }

    /**
     * @return array{parent_id: ?int, product_id: int}|null
     */
    public static function decode(string $variantId): ?array
    {
        if (preg_match('/^([1-9][0-9]*)$/', $variantId, $matches) === 1) {
            return ['parent_id' => null, 'product_id' => (int) $matches[1]];
        }
        if (preg_match('/^([1-9][0-9]*)-([1-9][0-9]*)$/', $variantId, $matches) === 1) {
            return ['parent_id' => (int) $matches[1], 'product_id' => (int) $matches[2]];
        }
        return null;
    }

    /**
     * Aggregates cart items into protocol checkout lines, preserving first-seen order.
     *
     * @param list<array{product_id: int, child_product_id: ?int, quantity: int}> $items
     * @return list<array{variant: string, quantity: int}>
     */
    public static function aggregateCartLines(array $items): array
    {
        /** @var array<string, int> $byVariant */
        $byVariant = [];
        foreach ($items as $item) {
            if ($item['product_id'] <= 0 || $item['quantity'] <= 0) {
                continue;
            }
            $variant = self::encode($item['product_id'], $item['child_product_id']);
            $byVariant[$variant] = ($byVariant[$variant] ?? 0) + $item['quantity'];
        }
        $lines = [];
        foreach ($byVariant as $variant => $quantity) {
            $lines[] = ['variant' => (string) $variant, 'quantity' => $quantity];
        }
        return $lines;
    }
}
