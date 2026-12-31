<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Model;

use BorderTabby\Protocol\Money;
use Magento\Catalog\Api\ProductRepositoryInterface;
use Magento\Framework\App\Config\ScopeConfigInterface;
use Magento\Framework\App\ObjectManager;
use Magento\Framework\App\ResourceConnection;
use Magento\Framework\DB\Adapter\AdapterInterface;
use Magento\Framework\Exception\NoSuchEntityException;
use Magento\Sales\Api\Data\OrderAddressInterfaceFactory;
use Magento\Sales\Api\Data\OrderInterfaceFactory;
use Magento\Sales\Api\Data\OrderItemInterfaceFactory;
use Magento\Sales\Api\Data\OrderPaymentInterfaceFactory;
use Magento\Sales\Api\OrderRepositoryInterface;
use Magento\Sales\Model\Order;
use Magento\SalesSequence\Model\Manager as SequenceManager;
use Magento\Store\Model\ScopeInterface;
use Magento\Store\Model\StoreManagerInterface;

/**
 * Magento 2 implementation of OrderCopyStorageInterface.
 *
 * Uses one InnoDB transaction for:
 *   1. Idempotency check on `bordertabby_order_copies` (`reference` PRIMARY KEY),
 *   2. Deterministic row locking on `cataloginventory_stock_item` (ascending `product_id`),
 *   3. MSI reservation (`PlaceReservationsForSalesEventInterface`) or legacy `qty` update,
 *   4. Direct `OrderRepositoryInterface::save()` (zero emails, exact merchant amounts).
 *
 * MSI classes are resolved dynamically via ObjectManager only when MSI is installed and
 * active, so the module also runs cleanly on stores with MSI disabled.
 */
class MagentoOrderCopyStorage implements OrderCopyStorageInterface
{
    private const COPY_TABLE = 'bordertabby_order_copies';

    public function __construct(
        private readonly ResourceConnection $resourceConnection,
        private readonly ProductRepositoryInterface $productRepository,
        private readonly OrderInterfaceFactory $orderFactory,
        private readonly OrderItemInterfaceFactory $orderItemFactory,
        private readonly OrderAddressInterfaceFactory $orderAddressFactory,
        private readonly OrderPaymentInterfaceFactory $orderPaymentFactory,
        private readonly OrderRepositoryInterface $orderRepository,
        private readonly SequenceManager $sequenceManager,
        private readonly StoreManagerInterface $storeManager,
        private readonly ScopeConfigInterface $scopeConfig,
        private readonly Config $config,
    ) {}

    /**
     * Each row is read as it is at that moment. In MySQL's usual isolation the salable
     * quantity, read after the lock, comes from before it, so two orders for one product
     * would both find enough; MariaDB refuses the lock instead (error 1020).
     */
    public function beginTransaction(): void
    {
        $this->connection()->query('SET TRANSACTION ISOLATION LEVEL READ COMMITTED');
        $this->connection()->beginTransaction();
    }

    public function commit(): void
    {
        $this->connection()->commit();
    }

    public function rollBack(): void
    {
        $this->connection()->rollBack();
    }

    public function lockCopyByReference(string $reference): ?array
    {
        $conn = $this->connection();
        $table = $this->resourceConnection->getTableName(self::COPY_TABLE);
        $sql = sprintf(
            'SELECT magento_order_id, took_stock FROM %s WHERE reference = :ref FOR UPDATE',
            $conn->quoteIdentifier($table),
        );
        $row = $conn->fetchRow($sql, ['ref' => $reference]);
        if (!is_array($row) || !isset($row['magento_order_id'])) {
            return null;
        }
        return [
            'magento_order_id' => (int) $row['magento_order_id'],
            'took_stock' => (bool) ((int) $row['took_stock']),
        ];
    }

    public function lockCopyByOrderId(int $magentoOrderId): ?array
    {
        $conn = $this->connection();
        $table = $this->resourceConnection->getTableName(self::COPY_TABLE);
        $sql = sprintf(
            'SELECT reference, magento_order_id, took_stock, stock_mode, stock_id, taken_json, cancelled_at '
            . 'FROM %s WHERE magento_order_id = :oid FOR UPDATE',
            $conn->quoteIdentifier($table),
        );
        $row = $conn->fetchRow($sql, ['oid' => $magentoOrderId]);
        if (!is_array($row) || !isset($row['reference'])) {
            return null;
        }
        $decoded = json_decode((string) $row['taken_json'], true);
        $taken = [];
        if (is_array($decoded)) {
            foreach ($decoded as $entry) {
                if (is_array($entry) && isset($entry['product_id'], $entry['sku'], $entry['quantity'])) {
                    $taken[] = [
                        'product_id' => (int) $entry['product_id'],
                        'sku' => (string) $entry['sku'],
                        'quantity' => (int) $entry['quantity'],
                    ];
                }
            }
        }
        return [
            'reference' => (string) $row['reference'],
            'magento_order_id' => (int) $row['magento_order_id'],
            'took_stock' => (bool) ((int) $row['took_stock']),
            'stock_mode' => (string) $row['stock_mode'],
            'stock_id' => $row['stock_id'] !== null ? (int) $row['stock_id'] : null,
            'taken' => $taken,
            'cancelled_at' => $row['cancelled_at'] !== null ? (string) $row['cancelled_at'] : null,
        ];
    }

    public function findProduct(int $productId): ?array
    {
        try {
            $product = $this->productRepository->getById($productId);
        } catch (NoSuchEntityException) {
            return null;
        }
        return [
            'product_id' => (int) $product->getId(),
            'sku' => (string) $product->getSku(),
            'name' => (string) $product->getName(),
        ];
    }

    public function lockAndCheckStock(array $neededByProductId): array
    {
        $msiStockId = $this->resolveMsiStockId();
        $defaultManageStock = (bool) $this->scopeConfig->getValue(
            'cataloginventory/item_options/manage_stock',
            ScopeInterface::SCOPE_STORE,
        );
        $defaultMinQty = (float) $this->scopeConfig->getValue(
            'cataloginventory/item_options/min_qty',
            ScopeInterface::SCOPE_STORE,
        );

        $toTake = [];
        foreach ($neededByProductId as $productId => $info) {
            $item = $this->lockLegacyStockItem($productId);
            if ($item === null) {
                return ['ok' => false, 'reason' => 'too_few_left'];
            }
            $managed = ((int) $item['use_config_manage_stock']) === 1
                ? $defaultManageStock
                : ((int) $item['manage_stock']) === 1;
            if (!$managed) {
                // Product does not track stock: allow order without taking stock.
                continue;
            }

            if ($msiStockId !== null) {
                $salable = $this->msiSalableQty($info['sku'], $msiStockId);
                if ($salable === null || $salable < $info['quantity']) {
                    return ['ok' => false, 'reason' => 'too_few_left'];
                }
            } else {
                $minQty = ((int) $item['use_config_min_qty']) === 1
                    ? $defaultMinQty
                    : (float) $item['min_qty'];
                $available = (int) floor((float) $item['qty'] - $minQty);
                if (((int) $item['is_in_stock']) !== 1 || $available < $info['quantity']) {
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
            'stock_mode' => $msiStockId !== null ? 'msi' : 'legacy',
            'stock_id' => $msiStockId,
            'to_take' => $toTake,
        ];
    }

    public function createOrder(array $data, array $resolvedLines): int
    {
        $store = $this->storeManager->getStore();
        $storeId = (int) $store->getId();
        $currency = (string) $data['currency'];
        $incrementId = $this->sequenceManager->getSequence('order', $storeId)->getNextValue();

        $subtotalMinor = 0;
        $totalQty = 0;
        $orderItems = [];
        foreach ($resolvedLines as $entry) {
            $line = $entry['line'];
            $qty = (int) $line['quantity'];
            $unitMinor = (int) $line['price_minor'];
            $rowMinor = $unitMinor * $qty;
            $subtotalMinor += $rowMinor;
            $totalQty += $qty;

            $unitMajor = Money::formatMajor($unitMinor, $currency);
            $rowMajor = Money::formatMajor($rowMinor, $currency);
            if ($unitMajor === null || $rowMajor === null) {
                throw new \RuntimeException('unsupported currency ' . $currency);
            }

            $item = $this->orderItemFactory->create();
            $item->setStoreId($storeId);
            $item->setProductId($entry['product_id']);
            $item->setProductType('simple');
            $item->setSku($entry['sku']);
            $item->setName((string) $line['name']);
            $item->setQtyOrdered((float) $qty);
            $item->setPrice((float) $unitMajor);
            $item->setBasePrice((float) $unitMajor);
            $item->setOriginalPrice((float) $unitMajor);
            $item->setPriceInclTax((float) $unitMajor);
            $item->setBasePriceInclTax((float) $unitMajor);
            $item->setRowTotal((float) $rowMajor);
            $item->setBaseRowTotal((float) $rowMajor);
            $item->setRowTotalInclTax((float) $rowMajor);
            $item->setBaseRowTotalInclTax((float) $rowMajor);
            $item->setTaxAmount(0.0);
            $item->setBaseTaxAmount(0.0);
            $orderItems[] = $item;
        }

        $grandMajor = Money::formatMajor($subtotalMinor, $currency);
        if ($grandMajor === null) {
            throw new \RuntimeException('unsupported currency ' . $currency);
        }
        $grandFloat = (float) $grandMajor;

        $orderEmail = $this->config->orderEmail((int) $store->getWebsiteId());
        $to = $data['ships_to'];

        $billing = $this->orderAddressFactory->create();
        $billing->setAddressType('billing');
        $billing->setFirstname('BorderTabby');
        $billing->setLastname('-');
        $billing->setCompany('BorderTabby');
        $billing->setEmail($orderEmail);
        $billing->setStreet([$to['line1']]);
        $billing->setCity($to['city']);
        $billing->setRegion($to['region'] !== '' ? $to['region'] : null);
        $billing->setPostcode($to['postcode'] !== '' ? $to['postcode'] : '-');
        $billing->setCountryId($to['country']);
        $billing->setTelephone('-');

        $shippingStreet = [$to['line1']];
        if ($to['line2'] !== '') {
            $shippingStreet[] = $to['line2'];
        }
        $shipping = $this->orderAddressFactory->create();
        $shipping->setAddressType('shipping');
        $shipping->setFirstname($to['name']);
        $shipping->setLastname('-');
        $shipping->setEmail($orderEmail);
        $shipping->setStreet($shippingStreet);
        $shipping->setCity($to['city']);
        $shipping->setRegion($to['region'] !== '' ? $to['region'] : null);
        $shipping->setPostcode($to['postcode'] !== '' ? $to['postcode'] : '-');
        $shipping->setCountryId($to['country']);
        $shipping->setTelephone('-');

        $payment = $this->orderPaymentFactory->create();
        $payment->setMethod('free');
        $payment->setAmountOrdered($grandFloat);
        $payment->setBaseAmountOrdered($grandFloat);
        $payment->setAmountPaid($grandFloat);
        $payment->setBaseAmountPaid($grandFloat);

        /** @var Order $order */
        $order = $this->orderFactory->create();
        $order->setIncrementId($incrementId);
        $order->setStoreId($storeId);
        $order->setState(Order::STATE_PROCESSING);
        $order->setStatus(Order::STATE_PROCESSING);
        $order->setCustomerIsGuest(1);
        $order->setCustomerEmail($orderEmail);
        $order->setCustomerFirstname('BorderTabby');
        $order->setCustomerLastname('-');
        $order->setOrderCurrencyCode($currency);
        $order->setBaseCurrencyCode($currency);
        $order->setGlobalCurrencyCode($currency);
        $order->setStoreCurrencyCode($currency);
        $order->setBaseToGlobalRate(1.0);
        $order->setBaseToOrderRate(1.0);
        $order->setStoreToBaseRate(1.0);
        $order->setStoreToOrderRate(1.0);
        $order->setSubtotal($grandFloat);
        $order->setBaseSubtotal($grandFloat);
        $order->setSubtotalInclTax($grandFloat);
        $order->setBaseSubtotalInclTax($grandFloat);
        $order->setGrandTotal($grandFloat);
        $order->setBaseGrandTotal($grandFloat);
        $order->setTotalPaid($grandFloat);
        $order->setBaseTotalPaid($grandFloat);
        $order->setShippingAmount(0.0);
        $order->setBaseShippingAmount(0.0);
        $order->setTaxAmount(0.0);
        $order->setBaseTaxAmount(0.0);
        $order->setTotalQtyOrdered((float) $totalQty);
        $order->setTotalItemCount(count($orderItems));
        $order->setBillingAddress($billing);
        $order->setShippingAddress($shipping);
        $order->setPayment($payment);
        $order->setItems($orderItems);
        $order->setCanSendNewEmailFlag(false);
        $order->setEmailSent(0);
        $order->addCommentToStatusHistory(
            sprintf(
                'BorderTabby order %s (ref %s). Refunds, returns and shipping labels are handled on BorderTabby.',
                $data['order_number'],
                $data['reference'],
            ),
            Order::STATE_PROCESSING,
            false,
        );

        $saved = $this->orderRepository->save($order);
        return (int) $saved->getEntityId();
    }

    public function takeStock(int $magentoOrderId, string $stockMode, ?int $stockId, array $toTake): void
    {
        if ($stockMode === 'msi' && $stockId !== null) {
            $this->placeMsiReservations($magentoOrderId, $stockId, $toTake, -1);
            return;
        }
        foreach ($toTake as $entry) {
            $this->adjustLegacyStock($entry['product_id'], -$entry['quantity']);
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
        $conn = $this->connection();
        $table = $this->resourceConnection->getTableName(self::COPY_TABLE);
        $conn->insert($table, [
            'reference' => $reference,
            'magento_order_id' => $magentoOrderId,
            'took_stock' => $tookStock ? 1 : 0,
            'stock_mode' => $stockMode,
            'stock_id' => $stockId,
            'taken_json' => json_encode($taken, JSON_THROW_ON_ERROR),
            'cancelled_at' => null,
            'created_at' => gmdate('Y-m-d H:i:s'),
        ]);
    }

    public function cancelOrder(int $magentoOrderId): void
    {
        try {
            /** @var Order $order */
            $order = $this->orderRepository->get($magentoOrderId);
        } catch (NoSuchEntityException) {
            return;
        }
        $order->setState(Order::STATE_CANCELED);
        $order->setStatus(Order::STATE_CANCELED);
        $order->setCanSendNewEmailFlag(false);
        $order->addCommentToStatusHistory('Cancelled by BorderTabby.', Order::STATE_CANCELED, false);
        $this->orderRepository->save($order);
    }

    public function restoreStock(int $magentoOrderId, string $stockMode, ?int $stockId, array $taken): void
    {
        // Lock stock items in deterministic ascending product_id order before restoring.
        $sorted = $taken;
        usort($sorted, static fn (array $a, array $b): int => $a['product_id'] <=> $b['product_id']);
        foreach ($sorted as $entry) {
            $this->lockLegacyStockItem($entry['product_id']);
        }

        if ($stockMode === 'msi' && $stockId !== null) {
            $this->placeMsiReservations($magentoOrderId, $stockId, $sorted, 1);
            return;
        }
        foreach ($sorted as $entry) {
            $this->adjustLegacyStock($entry['product_id'], $entry['quantity']);
        }
    }

    public function markCopyCancelled(string $reference): void
    {
        $conn = $this->connection();
        $table = $this->resourceConnection->getTableName(self::COPY_TABLE);
        $conn->update(
            $table,
            ['cancelled_at' => gmdate('Y-m-d H:i:s')],
            ['reference = ?' => $reference],
        );
    }

    private function connection(): AdapterInterface
    {
        return $this->resourceConnection->getConnection();
    }

    /**
     * @return array<string, mixed>|null
     */
    private function lockLegacyStockItem(int $productId): ?array
    {
        $conn = $this->connection();
        $table = $this->resourceConnection->getTableName('cataloginventory_stock_item');
        $sql = sprintf(
            'SELECT item_id, product_id, qty, is_in_stock, manage_stock, use_config_manage_stock, '
            . 'min_qty, use_config_min_qty, backorders, use_config_backorders '
            . 'FROM %s WHERE product_id = :pid ORDER BY item_id ASC LIMIT 1 FOR UPDATE',
            $conn->quoteIdentifier($table),
        );
        $row = $conn->fetchRow($sql, ['pid' => $productId]);
        return is_array($row) && isset($row['item_id']) ? $row : null;
    }

    private function adjustLegacyStock(int $productId, int $delta): void
    {
        $item = $this->lockLegacyStockItem($productId);
        if ($item === null) {
            return;
        }
        $defaultMinQty = (float) $this->scopeConfig->getValue(
            'cataloginventory/item_options/min_qty',
            ScopeInterface::SCOPE_STORE,
        );
        $minQty = ((int) $item['use_config_min_qty']) === 1
            ? $defaultMinQty
            : (float) $item['min_qty'];

        $newQty = (float) $item['qty'] + (float) $delta;
        $inStock = $newQty > $minQty ? 1 : 0;

        $conn = $this->connection();
        $table = $this->resourceConnection->getTableName('cataloginventory_stock_item');
        $conn->update(
            $table,
            ['qty' => $newQty, 'is_in_stock' => $inStock],
            ['item_id = ?' => (int) $item['item_id']],
        );
    }

    /**
     * Resolves the MSI stock_id for the current website, or null if MSI is not active.
     */
    private function resolveMsiStockId(): ?int
    {
        if (
            !interface_exists('Magento\\InventorySalesApi\\Api\\PlaceReservationsForSalesEventInterface')
            || !interface_exists('Magento\\InventorySalesApi\\Api\\GetProductSalableQtyInterface')
            || !interface_exists('Magento\\InventorySalesApi\\Api\\StockResolverInterface')
        ) {
            return null;
        }
        $conn = $this->connection();
        $resTable = $this->resourceConnection->getTableName('inventory_reservation');
        if (!$conn->isTableExists($resTable)) {
            return null;
        }
        $websiteCode = (string) $this->storeManager->getWebsite()->getCode();
        $om = ObjectManager::getInstance();
        $resolver = $om->get('Magento\\InventorySalesApi\\Api\\StockResolverInterface');
        $stock = $resolver->execute('website', $websiteCode);
        $stockId = (int) $stock->getStockId();
        return $stockId > 0 ? $stockId : null;
    }

    private function msiSalableQty(string $sku, int $stockId): ?int
    {
        $om = ObjectManager::getInstance();
        $getSalable = $om->get('Magento\\InventorySalesApi\\Api\\GetProductSalableQtyInterface');
        try {
            $qty = (float) $getSalable->execute($sku, $stockId);
        } catch (\Throwable) {
            return null;
        }
        return (int) floor($qty);
    }

    /**
     * Places MSI reservations (negative sign to reserve, positive sign to compensate on cancel).
     *
     * @param list<array{product_id: int, sku: string, quantity: int}> $entries
     */
    private function placeMsiReservations(int $magentoOrderId, int $stockId, array $entries, int $sign): void
    {
        $om = ObjectManager::getInstance();
        $placeReservations = $om->get('Magento\\InventorySalesApi\\Api\\PlaceReservationsForSalesEventInterface');
        $itemFactory = $om->get('Magento\\InventorySalesApi\\Api\\Data\\ItemToSellInterfaceFactory');
        $salesEventFactory = $om->get('Magento\\InventorySalesApi\\Api\\Data\\SalesEventInterfaceFactory');
        $salesChannelFactory = $om->get('Magento\\InventorySalesApi\\Api\\Data\\SalesChannelInterfaceFactory');

        $itemsToSell = [];
        foreach ($entries as $entry) {
            $itemsToSell[] = $itemFactory->create([
                'sku' => $entry['sku'],
                'qty' => (float) ($sign * $entry['quantity']),
            ]);
        }

        $websiteCode = (string) $this->storeManager->getWebsite()->getCode();
        $salesChannel = $salesChannelFactory->create([
            'data' => [
                'type' => 'website',
                'code' => $websiteCode,
            ],
        ]);
        $eventType = $sign < 0 ? 'order_placed' : 'order_canceled';
        $salesEvent = $salesEventFactory->create([
            'type' => $eventType,
            'objectType' => 'order',
            'objectId' => (string) $magentoOrderId,
        ]);

        $placeReservations->execute($itemsToSell, $salesChannel, $salesEvent);
    }
}
