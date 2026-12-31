<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Model;

use BorderTabby\Protocol\CopyWire;

/**
 * HTTP response produced by OrderCopyProcessor.
 */
class OrderCopyResponse
{
    /**
     * @param array<string, mixed>|null $body
     */
    public function __construct(
        public readonly int $status,
        public readonly ?array $body,
    ) {}
}

/**
 * Platform-tested business logic for POST /bordertabby/v1/orders and
 * POST /bordertabby/v1/orders/{id}/cancel (docs/design-in-shop.md §4).
 */
class OrderCopyProcessor
{
    public const UNAUTHORIZED_CODE = 'bordertabby_rest_unauthorized';

    public function __construct(
        private readonly OrderCopyStorageInterface $storage,
    ) {}

    public function create(string $storedWriteKey, string $givenWriteKey, string $rawBody): OrderCopyResponse
    {
        if (!CopyWire::isAuthorized($storedWriteKey, $givenWriteKey)) {
            return new OrderCopyResponse(401, [
                'code' => self::UNAUTHORIZED_CODE,
                'error' => 'Invalid or missing write key.',
            ]);
        }

        $parsed = CopyWire::parseCreateRequest($rawBody);
        if (!$parsed['ok']) {
            return new OrderCopyResponse(422, ['error' => $parsed['error']]);
        }
        $data = $parsed['data'];

        $this->storage->beginTransaction();
        $inTx = true;
        try {
            $existing = $this->storage->lockCopyByReference($data['reference']);
            if ($existing !== null) {
                $this->storage->commit();
                $inTx = false;
                return new OrderCopyResponse(200, [
                    'order' => (string) $existing['magento_order_id'],
                    'took_stock' => $existing['took_stock'],
                ]);
            }

            $resolvedLines = [];
            /** @var array<int, array{sku: string, quantity: int}> $neededByProductId */
            $neededByProductId = [];

            foreach ($data['lines'] as $line) {
                $decoded = VariantId::decode((string) $line['variant']);
                if ($decoded === null) {
                    $this->storage->rollBack();
                    $inTx = false;
                    return new OrderCopyResponse(422, ['error' => 'invalid variant id: ' . $line['variant']]);
                }
                $product = $this->storage->findProduct($decoded['product_id']);
                if ($product === null) {
                    $this->storage->rollBack();
                    $inTx = false;
                    return new OrderCopyResponse(422, ['error' => 'unknown product: ' . $decoded['product_id']]);
                }
                $resolvedLines[] = [
                    'product_id' => $product['product_id'],
                    'parent_id' => $decoded['parent_id'],
                    'sku' => $product['sku'],
                    'line' => $line,
                ];
                if ($line['takes_stock']) {
                    $pid = $product['product_id'];
                    if (!isset($neededByProductId[$pid])) {
                        $neededByProductId[$pid] = ['sku' => $product['sku'], 'quantity' => 0];
                    }
                    $neededByProductId[$pid]['quantity'] += (int) $line['quantity'];
                }
            }

            // Lock products in deterministic ascending product_id order to avoid deadlocks.
            ksort($neededByProductId, SORT_NUMERIC);

            $stockMode = 'none';
            $stockId = null;
            $toTake = [];
            if (count($neededByProductId) > 0) {
                $check = $this->storage->lockAndCheckStock($neededByProductId);
                if (!$check['ok']) {
                    $this->storage->rollBack();
                    $inTx = false;
                    return $this->madeMeanwhile($data['reference'])
                        ?? new OrderCopyResponse(409, ['error' => $check['reason']]);
                }
                $stockMode = $check['stock_mode'];
                $stockId = $check['stock_id'];
                $toTake = $check['to_take'];
            }

            $tookStock = count($toTake) > 0;
            $orderId = $this->storage->createOrder($data, $resolvedLines);

            if ($tookStock) {
                $this->storage->takeStock($orderId, $stockMode, $stockId, $toTake);
            }

            $this->storage->insertCopy(
                $data['reference'],
                $orderId,
                $tookStock,
                $tookStock ? $stockMode : 'none',
                $tookStock ? $stockId : null,
                $toTake,
            );

            $this->storage->commit();
            $inTx = false;

            return new OrderCopyResponse(200, [
                'order' => (string) $orderId,
                'took_stock' => $tookStock,
            ]);
        } catch (\Throwable $e) {
            if ($inTx) {
                $this->storage->rollBack();
            }
            return $this->madeMeanwhile($data['reference'])
                ?? new OrderCopyResponse(500, ['error' => $e->getMessage()]);
        }
    }

    /**
     * The same request, sent again while the first was still under way, waits for that one's
     * locks and then finds its stock taken or its reference used: the answer is its order.
     */
    private function madeMeanwhile(string $reference): ?OrderCopyResponse
    {
        $copy = $this->storage->lockCopyByReference($reference);
        if ($copy === null) {
            return null;
        }
        return new OrderCopyResponse(200, [
            'order' => (string) $copy['magento_order_id'],
            'took_stock' => $copy['took_stock'],
        ]);
    }

    public function cancel(
        string $storedWriteKey,
        string $givenWriteKey,
        int $magentoOrderId,
        string $rawBody,
    ): OrderCopyResponse {
        if (!CopyWire::isAuthorized($storedWriteKey, $givenWriteKey)) {
            return new OrderCopyResponse(401, [
                'code' => self::UNAUTHORIZED_CODE,
                'error' => 'Invalid or missing write key.',
            ]);
        }

        $parsed = CopyWire::parseCancelRequest($rawBody);
        if (!$parsed['ok']) {
            return new OrderCopyResponse(422, ['error' => $parsed['error']]);
        }
        $putBack = $parsed['put_back'];

        $this->storage->beginTransaction();
        $inTx = true;
        try {
            $row = $this->storage->lockCopyByOrderId($magentoOrderId);
            if ($row === null) {
                $this->storage->rollBack();
                $inTx = false;
                return new OrderCopyResponse(404, ['error' => 'not_found']);
            }
            if ($row['cancelled_at'] !== null) {
                $this->storage->commit();
                $inTx = false;
                return new OrderCopyResponse(204, null);
            }

            $this->storage->cancelOrder($magentoOrderId);

            if ($putBack && $row['took_stock'] && count($row['taken']) > 0) {
                $this->storage->restoreStock(
                    $magentoOrderId,
                    $row['stock_mode'],
                    $row['stock_id'],
                    $row['taken'],
                );
            }

            $this->storage->markCopyCancelled($row['reference']);
            $this->storage->commit();
            $inTx = false;

            return new OrderCopyResponse(204, null);
        } catch (\Throwable $e) {
            if ($inTx) {
                $this->storage->rollBack();
            }
            return new OrderCopyResponse(500, ['error' => $e->getMessage()]);
        }
    }
}
