<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Model;

/**
 * Storage and inventory operations needed by OrderCopyProcessor inside a single
 * InnoDB transaction. Implemented by MagentoOrderCopyStorage in Magento 2 and by
 * an in-memory double in PHP unit tests.
 */
interface OrderCopyStorageInterface
{
    public function beginTransaction(): void;

    public function commit(): void;

    public function rollBack(): void;

    /**
     * Locks and returns an existing copy row by BorderTabby reference, or null.
     *
     * @return array{magento_order_id: int, took_stock: bool}|null
     */
    public function lockCopyByReference(string $reference): ?array;

    /**
     * Locks and returns an existing copy row by Magento order entity_id, or null.
     *
     * @return array{
     *     reference: string,
     *     magento_order_id: int,
     *     took_stock: bool,
     *     stock_mode: string,
     *     stock_id: ?int,
     *     taken: list<array{product_id: int, sku: string, quantity: int}>,
     *     cancelled_at: ?string,
     * }|null
     */
    public function lockCopyByOrderId(int $magentoOrderId): ?array;

    /**
     * Resolves a simple product by entity_id, returning its SKU and name, or null if missing.
     *
     * @return array{product_id: int, sku: string, name: string}|null
     */
    public function findProduct(int $productId): ?array;

    /**
     * Locks stock rows for the given product IDs (already sorted ascending) and verifies
     * that each managed product has enough salable/available stock.
     *
     * @param array<int, array{sku: string, quantity: int}> $neededByProductId
     * @return array{
     *     ok: true,
     *     stock_mode: string,
     *     stock_id: ?int,
     *     to_take: list<array{product_id: int, sku: string, quantity: int}>,
     * }|array{ok: false, reason: string}
     */
    public function lockAndCheckStock(array $neededByProductId): array;

    /**
     * Creates the Magento sales_order (without sending emails and without automatic stock deduction)
     * and returns its entity_id.
     *
     * @param array<string, mixed> $data
     * @param list<array{product_id: int, parent_id: ?int, sku: string, line: array<string, mixed>}> $resolvedLines
     */
    public function createOrder(array $data, array $resolvedLines): int;

    /**
     * Reserves (MSI) or deducts (legacy) stock for the already-locked products inside the
     * active transaction.
     *
     * @param list<array{product_id: int, sku: string, quantity: int}> $toTake
     */
    public function takeStock(int $magentoOrderId, string $stockMode, ?int $stockId, array $toTake): void;

    /**
     * Inserts the bordertabby_order_copies ledger row.
     *
     * @param list<array{product_id: int, sku: string, quantity: int}> $taken
     */
    public function insertCopy(
        string $reference,
        int $magentoOrderId,
        bool $tookStock,
        string $stockMode,
        ?int $stockId,
        array $taken,
    ): void;

    /**
     * Marks the Magento order canceled without sending emails or auto-restoring stock.
     */
    public function cancelOrder(int $magentoOrderId): void;

    /**
     * Compensates (MSI) or restores (legacy) stock inside the active transaction.
     *
     * @param list<array{product_id: int, sku: string, quantity: int}> $taken
     */
    public function restoreStock(int $magentoOrderId, string $stockMode, ?int $stockId, array $taken): void;

    /**
     * Marks the bordertabby_order_copies row as cancelled.
     */
    public function markCopyCancelled(string $reference): void;
}
