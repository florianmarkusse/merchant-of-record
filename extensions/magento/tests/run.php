<?php
declare(strict_types=1);

require_once __DIR__ . '/../../php/Money.php';
require_once __DIR__ . '/../../php/CopyWire.php';
require_once __DIR__ . '/../Model/VariantId.php';
require_once __DIR__ . '/../Model/OrderCopyStorageInterface.php';
require_once __DIR__ . '/../Model/OrderCopyProcessor.php';

use BorderTabby\Extension\Model\OrderCopyProcessor;
use BorderTabby\Extension\Model\OrderCopyStorageInterface;
use BorderTabby\Extension\Model\VariantId;

$failures = 0;

function check(bool $condition, string $label): void
{
    global $failures;
    if (!$condition) {
        fwrite(STDERR, "FAIL: {$label}\n");
        $failures++;
    }
}

// --- VariantId tests ---------------------------------------------------------

check(VariantId::encode(42) === '42', 'encode standalone simple product');
check(VariantId::encode(42, null) === '42', 'encode standalone simple with null child');
check(VariantId::encode(20, 21) === '20-21', 'encode configurable child product');

check(VariantId::decode('42') === ['parent_id' => null, 'product_id' => 42], 'decode standalone simple');
check(VariantId::decode('20-21') === ['parent_id' => 20, 'product_id' => 21], 'decode configurable child');
check(VariantId::decode('0') === null, 'decode rejects zero');
check(VariantId::decode('20-0') === null, 'decode rejects zero child');
check(VariantId::decode('0-21') === null, 'decode rejects zero parent');
check(VariantId::decode('abc') === null, 'decode rejects non-numeric');
check(VariantId::decode('20-21-22') === null, 'decode rejects extra segment');
check(VariantId::decode('-5') === null, 'decode rejects negative');

$aggregated = VariantId::aggregateCartLines([
    ['product_id' => 20, 'child_product_id' => 21, 'quantity' => 2],
    ['product_id' => 42, 'child_product_id' => null, 'quantity' => 1],
    ['product_id' => 20, 'child_product_id' => 21, 'quantity' => 3],
    ['product_id' => 0, 'child_product_id' => null, 'quantity' => 5],
]);
check(
    $aggregated === [
        ['variant' => '20-21', 'quantity' => 5],
        ['variant' => '42', 'quantity' => 1],
    ],
    'aggregateCartLines merges duplicate variants and preserves order',
);

// --- In-memory storage double for OrderCopyProcessor -------------------------

class FakeMagentoStorage implements OrderCopyStorageInterface
{
    public string $mode = 'msi';
    public ?int $msiStockId = 1;
    public int $nextOrderId = 100;
    public int $txDepth = 0;
    public int $commits = 0;
    public int $rollbacks = 0;

    /** @var array<int, array{sku: string, name: string, managed: bool, qty: int, in_stock: bool}> */
    public array $products = [];

    /** @var list<array{order_id: int, stock_id: int, sku: string, qty: int}> */
    public array $msiReservations = [];

    /** @var array<int, array{status: string, data: array<string, mixed>, lines: array<int, mixed>}> */
    public array $orders = [];

    /** @var array<string, array<string, mixed>> */
    public array $copies = [];

    /** @var list<int> */
    public array $lastLockedOrder = [];

    public function beginTransaction(): void
    {
        $this->txDepth++;
    }

    public function commit(): void
    {
        $this->txDepth--;
        $this->commits++;
    }

    public function rollBack(): void
    {
        $this->txDepth--;
        $this->rollbacks++;
    }

    public function lockCopyByReference(string $reference): ?array
    {
        if (!isset($this->copies[$reference])) {
            return null;
        }
        return [
            'magento_order_id' => $this->copies[$reference]['magento_order_id'],
            'took_stock' => $this->copies[$reference]['took_stock'],
        ];
    }

    public function lockCopyByOrderId(int $magentoOrderId): ?array
    {
        foreach ($this->copies as $row) {
            if ($row['magento_order_id'] === $magentoOrderId) {
                return $row;
            }
        }
        return null;
    }

    public function findProduct(int $productId): ?array
    {
        if (!isset($this->products[$productId])) {
            return null;
        }
        $p = $this->products[$productId];
        return ['product_id' => $productId, 'sku' => $p['sku'], 'name' => $p['name']];
    }

    public function salableQty(int $productId): int
    {
        $p = $this->products[$productId];
        $qty = $p['qty'];
        if ($this->mode === 'msi') {
            foreach ($this->msiReservations as $res) {
                if ($res['sku'] === $p['sku'] && $res['stock_id'] === $this->msiStockId) {
                    $qty += $res['qty'];
                }
            }
        }
        return $qty;
    }

    public function lockAndCheckStock(array $neededByProductId): array
    {
        $this->lastLockedOrder = array_keys($neededByProductId);
        $toTake = [];
        foreach ($neededByProductId as $productId => $info) {
            if (!isset($this->products[$productId])) {
                return ['ok' => false, 'reason' => 'too_few_left'];
            }
            $p = $this->products[$productId];
            if (!$p['managed']) {
                continue;
            }
            if ($this->mode === 'msi') {
                if ($this->salableQty($productId) < $info['quantity']) {
                    return ['ok' => false, 'reason' => 'too_few_left'];
                }
            } else {
                if (!$p['in_stock'] || $p['qty'] < $info['quantity']) {
                    return ['ok' => false, 'reason' => 'too_few_left'];
                }
            }
            $toTake[] = [
                'product_id' => $productId,
                'sku' => $info['sku'],
                'quantity' => $info['quantity'],
            ];
        }
        return [
            'ok' => true,
            'stock_mode' => $this->mode === 'msi' ? 'msi' : 'legacy',
            'stock_id' => $this->mode === 'msi' ? $this->msiStockId : null,
            'to_take' => $toTake,
        ];
    }

    public function createOrder(array $data, array $resolvedLines): int
    {
        $id = $this->nextOrderId++;
        $this->orders[$id] = [
            'status' => 'processing',
            'data' => $data,
            'lines' => $resolvedLines,
        ];
        return $id;
    }

    public function takeStock(int $magentoOrderId, string $stockMode, ?int $stockId, array $toTake): void
    {
        if ($stockMode === 'msi' && $stockId !== null) {
            foreach ($toTake as $entry) {
                $this->msiReservations[] = [
                    'order_id' => $magentoOrderId,
                    'stock_id' => $stockId,
                    'sku' => $entry['sku'],
                    'qty' => -$entry['quantity'],
                ];
            }
            return;
        }
        foreach ($toTake as $entry) {
            $pid = $entry['product_id'];
            $this->products[$pid]['qty'] -= $entry['quantity'];
            $this->products[$pid]['in_stock'] = $this->products[$pid]['qty'] > 0;
        }
    }

    public function insertCopy(
        string $reference,
        int $magentoOrderId,
        bool $tookStock,
        string $stockMode,
        ?int $stockId,
        array $taken,
    ): void {
        $this->copies[$reference] = [
            'reference' => $reference,
            'magento_order_id' => $magentoOrderId,
            'took_stock' => $tookStock,
            'stock_mode' => $stockMode,
            'stock_id' => $stockId,
            'taken' => $taken,
            'cancelled_at' => null,
        ];
    }

    public function cancelOrder(int $magentoOrderId): void
    {
        if (isset($this->orders[$magentoOrderId])) {
            $this->orders[$magentoOrderId]['status'] = 'canceled';
        }
    }

    public function restoreStock(int $magentoOrderId, string $stockMode, ?int $stockId, array $taken): void
    {
        if ($stockMode === 'msi' && $stockId !== null) {
            foreach ($taken as $entry) {
                $this->msiReservations[] = [
                    'order_id' => $magentoOrderId,
                    'stock_id' => $stockId,
                    'sku' => $entry['sku'],
                    'qty' => $entry['quantity'],
                ];
            }
            return;
        }
        foreach ($taken as $entry) {
            $pid = $entry['product_id'];
            $this->products[$pid]['qty'] += $entry['quantity'];
            $this->products[$pid]['in_stock'] = $this->products[$pid]['qty'] > 0;
        }
    }

    public function markCopyCancelled(string $reference): void
    {
        $this->copies[$reference]['cancelled_at'] = '2026-12-30 12:00:00';
    }
}

function makeOrderBody(string $ref, array $lines): string
{
    return json_encode([
        'reference' => $ref,
        'order_number' => 'ord_019b8a1c7e5d7c3f8a2b4d6e8f0a1b2c',
        'ships_to' => [
            'name' => 'A Buyer',
            'line1' => '1 Orchard Rd',
            'line2' => null,
            'city' => 'Singapore',
            'region' => null,
            'postcode' => '238823',
            'country' => 'SG',
        ],
        'lines' => $lines,
    ], JSON_THROW_ON_ERROR);
}

$key = 'write-secret-key';

// --- MSI order copy + idempotency + multi-listing aggregation + cancel -------

$storage = new FakeMagentoStorage();
$storage->products = [
    10 => ['sku' => 'TEE-S', 'name' => 'Tee S', 'managed' => true, 'qty' => 5, 'in_stock' => true],
    21 => ['sku' => 'HAT-M', 'name' => 'Hat M', 'managed' => true, 'qty' => 3, 'in_stock' => true],
    30 => ['sku' => 'DIGITAL', 'name' => 'Guide', 'managed' => false, 'qty' => 0, 'in_stock' => true],
];
$proc = new OrderCopyProcessor($storage);

// Unauthorized returns 401 with bordertabby_rest_unauthorized
$unauth = $proc->create($key, 'wrong-key', '{}');
check(
    $unauth->status === 401 && ($unauth->body['code'] ?? '') === 'bordertabby_rest_unauthorized',
    'create rejects bad write key with 401 and bordertabby_rest_unauthorized',
);

// Multi-listing: "10" and "99-10" share simple product 10, plus "20-21" (product 21) -> locks [10, 21] in ascending order
$body1 = makeOrderBody('ref-1', [
    ['variant' => '20-21', 'name' => 'Hat M', 'quantity' => 2, 'price_minor' => 1500, 'currency' => 'SGD', 'takes_stock' => true],
    ['variant' => '99-10', 'name' => 'Tee S (bundle)', 'quantity' => 2, 'price_minor' => 2000, 'currency' => 'SGD', 'takes_stock' => true],
    ['variant' => '10', 'name' => 'Tee S', 'quantity' => 1, 'price_minor' => 2000, 'currency' => 'SGD', 'takes_stock' => true],
]);
$res1 = $proc->create($key, $key, $body1);
check($res1->status === 200 && $res1->body === ['order' => '100', 'took_stock' => true], 'MSI create succeeds');
check($storage->lastLockedOrder === [10, 21], 'locks product_ids in ascending numeric order');
check($storage->salableQty(10) === 2, 'MSI salable qty reduced by aggregated 3 (5 -> 2)');
check($storage->salableQty(21) === 1, 'MSI salable qty reduced by 2 (3 -> 1)');
check($storage->txDepth === 0, 'transaction closed after create');

// Repeat with same reference returns same order without reserving again
$res1Repeat = $proc->create($key, $key, $body1);
check($res1Repeat->status === 200 && $res1Repeat->body === ['order' => '100', 'took_stock' => true], 'idempotent repeat returns same order');
check($storage->salableQty(10) === 2 && $storage->salableQty(21) === 1, 'repeat does not double-reserve stock');

// Too few left returns 409 and creates no order
$bodyTooMany = makeOrderBody('ref-2', [
    ['variant' => '10', 'name' => 'Tee S', 'quantity' => 3, 'price_minor' => 2000, 'currency' => 'SGD', 'takes_stock' => true],
]);
$resTooMany = $proc->create($key, $key, $bodyTooMany);
check($resTooMany->status === 409, 'too few left returns 409');
check(!isset($storage->orders[101]), 'no order created on 409');
check($storage->salableQty(10) === 2, 'salable qty unchanged on 409');

// takes_stock=false succeeds even when salable qty is insufficient
$bodySetAside = makeOrderBody('ref-3', [
    ['variant' => '10', 'name' => 'Tee S', 'quantity' => 99, 'price_minor' => 2000, 'currency' => 'SGD', 'takes_stock' => false],
]);
$resSetAside = $proc->create($key, $key, $bodySetAside);
check($resSetAside->status === 200 && $resSetAside->body === ['order' => '101', 'took_stock' => false], 'takes_stock=false skips stock check');
check($storage->salableQty(10) === 2, 'takes_stock=false leaves stock unchanged');

// Unmanaged product with takes_stock=true succeeds with took_stock=false
$bodyUnmanaged = makeOrderBody('ref-4', [
    ['variant' => '30', 'name' => 'Guide', 'quantity' => 5, 'price_minor' => 500, 'currency' => 'SGD', 'takes_stock' => true],
]);
$resUnmanaged = $proc->create($key, $key, $bodyUnmanaged);
check($resUnmanaged->status === 200 && $resUnmanaged->body === ['order' => '102', 'took_stock' => false], 'unmanaged product sets took_stock=false');

// Cancel with put_back=true compensates MSI reservations once
$cancel1 = $proc->cancel($key, $key, 100, '{"put_back":true}');
check($cancel1->status === 204, 'cancel returns 204');
check($storage->orders[100]['status'] === 'canceled', 'Magento order marked canceled');
check($storage->salableQty(10) === 5 && $storage->salableQty(21) === 3, 'MSI reservations compensated on put_back=true');

// Second cancel is idempotent and does not double-restore
$cancel1Again = $proc->cancel($key, $key, 100, '{"put_back":true}');
check($cancel1Again->status === 204, 'second cancel returns 204');
check($storage->salableQty(10) === 5 && $storage->salableQty(21) === 3, 'second cancel does not double-restore');

// Cancel unknown order returns 404
$cancelMissing = $proc->cancel($key, $key, 9999, '{"put_back":true}');
check($cancelMissing->status === 404, 'cancel unknown order returns 404');

// Invalid variant / unknown product returns 422
$badVariant = makeOrderBody('ref-bad-var', [
    ['variant' => 'bad', 'name' => 'X', 'quantity' => 1, 'price_minor' => 100, 'currency' => 'SGD', 'takes_stock' => true],
]);
check($proc->create($key, $key, $badVariant)->status === 422, 'invalid variant returns 422');

$unknownProduct = makeOrderBody('ref-missing', [
    ['variant' => '888', 'name' => 'X', 'quantity' => 1, 'price_minor' => 100, 'currency' => 'SGD', 'takes_stock' => true],
]);
check($proc->create($key, $key, $unknownProduct)->status === 422, 'unknown product returns 422');

// --- Legacy inventory mode (no MSI) + put_back=false -------------------------

$legacy = new FakeMagentoStorage();
$legacy->mode = 'legacy';
$legacy->msiStockId = null;
$legacy->products = [
    10 => ['sku' => 'TEE-S', 'name' => 'Tee S', 'managed' => true, 'qty' => 2, 'in_stock' => true],
];
$legacyProc = new OrderCopyProcessor($legacy);

$legCreate = $legacyProc->create($key, $key, makeOrderBody('leg-1', [
    ['variant' => '10', 'name' => 'Tee S', 'quantity' => 2, 'price_minor' => 2000, 'currency' => 'SGD', 'takes_stock' => true],
]));
check($legCreate->status === 200 && $legCreate->body === ['order' => '100', 'took_stock' => true], 'legacy create takes all stock');
check($legacy->products[10]['qty'] === 0 && $legacy->products[10]['in_stock'] === false, 'legacy qty hits 0 and flips out of stock');

// Cancel with put_back=false leaves stock at 0
$legCancelNoPutBack = $legacyProc->cancel($key, $key, 100, '{"put_back":false}');
check($legCancelNoPutBack->status === 204, 'legacy cancel put_back=false returns 204');
check($legacy->products[10]['qty'] === 0 && $legacy->products[10]['in_stock'] === false, 'put_back=false leaves legacy stock reduced');

/** The same request, sent again while the first was under way, has just made its copy. */
class OvertakenStorage extends FakeMagentoStorage
{
    public function lockAndCheckStock(array $neededByProductId): array
    {
        parent::insertCopy('r-twice', 77, true, 'msi', 1, []);
        return parent::lockAndCheckStock($neededByProductId);
    }

    public function insertCopy(
        string $reference,
        int $magentoOrderId,
        bool $tookStock,
        string $stockMode,
        ?int $stockId,
        array $taken,
    ): void {
        throw new RuntimeException('Duplicate entry');
    }
}

foreach ([5 => 'its copy is made', 0 => 'it took the last ones'] as $left => $case) {
    $overtaken = new OvertakenStorage();
    $overtaken->products[10] = ['sku' => 'T', 'name' => 'Tee', 'managed' => true, 'qty' => $left, 'in_stock' => $left > 0];
    $answer = (new OrderCopyProcessor($overtaken))->create('k', 'k', makeOrderBody('r-twice', [[
        'variant' => '10', 'name' => 'Tee', 'quantity' => 1,
        'price_minor' => 2900, 'currency' => 'SGD', 'takes_stock' => true,
    ]]));
    check(
        $answer->status === 200 && $answer->body === ['order' => '77', 'took_stock' => true],
        "a request overtaken by its first sending gets that one's order ({$case})",
    );
    check($overtaken->txDepth === 0, 'no transaction is left open');
}

require __DIR__ . '/storage.php';
require __DIR__ . '/buy_abroad.php';

if ($failures > 0) {
    fwrite(STDERR, "{$failures} failure(s) in Magento PHP tests\n");
    exit(1);
}
echo "OK: Magento PHP tests passed\n";
