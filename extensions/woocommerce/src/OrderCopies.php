<?php
declare(strict_types=1);

namespace BorderTabby\WooCommerce;

use BorderTabby\Protocol\CopyWire;
use BorderTabby\Protocol\Money;

/**
 * REST endpoints for BorderTabby order copies (docs/design-in-shop.md §4):
 * - POST /wp-json/bordertabby/v1/orders
 * - POST /wp-json/bordertabby/v1/orders/{id}/cancel
 *
 * Uses a dedicated InnoDB table with reference PRIMARY KEY (vendor_constraint)
 * and row locks on product stock inside one transaction.
 */
final class OrderCopies
{
    private const NAMESPACE = 'bordertabby/v1';

    /** @var list<string> */
    private const EMAIL_IDS = [
        'new_order',
        'cancelled_order',
        'failed_order',
        'customer_on_hold_order',
        'customer_processing_order',
        'customer_completed_order',
        'customer_refunded_order',
        'customer_invoice',
        'customer_note',
    ];

    public static function register(): void
    {
        add_action('rest_api_init', [self::class, 'registerRoutes']);
    }

    public static function tableName(): string
    {
        global $wpdb;
        return $wpdb->prefix . 'bordertabby_order_copies';
    }

    public static function ensureTable(): void
    {
        global $wpdb;
        $table = self::tableName();
        $charset = $wpdb->get_charset_collate();
        $wpdb->query(
            "CREATE TABLE IF NOT EXISTS {$table} (
                reference VARCHAR(64) NOT NULL,
                wc_order_id BIGINT UNSIGNED NOT NULL,
                took_stock TINYINT(1) NOT NULL DEFAULT 0,
                taken_json LONGTEXT NOT NULL,
                cancelled_at DATETIME NULL,
                created_at DATETIME NOT NULL,
                PRIMARY KEY (reference),
                KEY wc_order_id (wc_order_id)
            ) ENGINE=InnoDB {$charset}"
        );
    }

    public static function registerRoutes(): void
    {
        register_rest_route(self::NAMESPACE, '/orders', [
            'methods' => 'POST',
            'callback' => [self::class, 'handleCreate'],
            'permission_callback' => [self::class, 'checkWriteKey'],
        ]);
        register_rest_route(self::NAMESPACE, '/orders/(?P<id>[1-9][0-9]*)/cancel', [
            'methods' => 'POST',
            'callback' => [self::class, 'handleCancel'],
            'permission_callback' => [self::class, 'checkWriteKey'],
        ]);
    }

    /**
     * @return true|\WP_Error
     */
    public static function checkWriteKey(\WP_REST_Request $request)
    {
        $stored = (string) get_option(Admin::OPTION_WRITE_KEY, '');
        $given = (string) $request->get_header(CopyWire::WRITE_KEY_HEADER);
        if (!CopyWire::isAuthorized($stored, $given)) {
            return new \WP_Error(
                'bordertabby_rest_unauthorized',
                'Invalid or missing write key.',
                ['status' => 401],
            );
        }
        return true;
    }

    public static function handleCreate(\WP_REST_Request $request): \WP_REST_Response
    {
        global $wpdb;
        self::ensureTable();

        $parsed = CopyWire::parseCreateRequest($request->get_body());
        if (!$parsed['ok']) {
            return new \WP_REST_Response(['error' => $parsed['error']], 422);
        }
        $data = $parsed['data'];
        $table = self::tableName();

        self::begin();
        $inTx = true;
        $changedProducts = [];

        try {
            $existing = $wpdb->get_row(
                $wpdb->prepare(
                    "SELECT wc_order_id, took_stock FROM {$table} WHERE reference = %s FOR UPDATE",
                    $data['reference'],
                ),
            );
            self::throwIfRefused();
            if ($existing !== null) {
                $wpdb->query('COMMIT');
                $inTx = false;
                return new \WP_REST_Response([
                    'order' => (string) $existing->wc_order_id,
                    'took_stock' => (bool) $existing->took_stock,
                ], 200);
            }

            // Resolve every line's product and compute stock deductions needed.
            $resolvedLines = [];
            /** @var array<int, int> $neededByStockId */
            $neededByStockId = [];

            foreach ($data['lines'] as $line) {
                $decoded = VariantId::decode($line['variant']);
                if ($decoded === null) {
                    $wpdb->query('ROLLBACK');
                    $inTx = false;
                    return new \WP_REST_Response(['error' => 'invalid variant id: ' . $line['variant']], 422);
                }
                $product = wc_get_product($decoded['id']);
                if (!$product) {
                    $wpdb->query('ROLLBACK');
                    $inTx = false;
                    return new \WP_REST_Response(['error' => 'unknown product: ' . $decoded['id']], 422);
                }
                $resolvedLines[] = [
                    'product' => $product,
                    'attributes' => $decoded['attributes'],
                    'line' => $line,
                ];
                if ($line['takes_stock']) {
                    $managedId = (int) $product->get_stock_managed_by_id();
                    $neededByStockId[$managedId] = ($neededByStockId[$managedId] ?? 0) + (int) $line['quantity'];
                }
            }

            // Lock stock rows in deterministic ascending product id order and verify availability.
            ksort($neededByStockId, SORT_NUMERIC);
            /** @var array<int, array{quantity: int, before: int}> $toDecrement */
            $toDecrement = [];
            foreach ($neededByStockId as $managedId => $needed) {
                $stockRow = self::lockStockMeta($managedId);
                if ($stockRow['manage_stock'] !== 'yes') {
                    // Product does not track stock: still allow, nothing to decrement.
                    continue;
                }
                if ($stockRow['stock_status'] !== 'instock' || $stockRow['stock'] < $needed) {
                    $wpdb->query('ROLLBACK');
                    $inTx = false;
                    return self::madeMeanwhile($data['reference'])
                        ?? new \WP_REST_Response(['error' => 'too_few_left'], 409);
                }
                $toDecrement[$managedId] = [
                    'quantity' => $needed,
                    'before' => $stockRow['stock'],
                ];
            }

            $tookStock = count($toDecrement) > 0;
            $order = self::createWooOrder($data, $resolvedLines, $tookStock);

            $takenRecord = [];
            foreach ($toDecrement as $managedId => $info) {
                $after = $info['before'] - $info['quantity'];
                self::setLockedStockMeta($managedId, $after);
                $takenRecord[] = ['product_id' => $managedId, 'quantity' => $info['quantity']];
                $changedProducts[] = $managedId;
            }

            $inserted = $wpdb->insert(
                $table,
                [
                    'reference' => $data['reference'],
                    'wc_order_id' => $order->get_id(),
                    'took_stock' => $tookStock ? 1 : 0,
                    'taken_json' => json_encode($takenRecord, JSON_THROW_ON_ERROR),
                    'cancelled_at' => null,
                    'created_at' => gmdate('Y-m-d H:i:s'),
                ],
                ['%s', '%d', '%d', '%s', '%s', '%s'],
            );
            if ($inserted === false) {
                throw new \RuntimeException('failed to insert bordertabby_order_copies row');
            }

            $wpdb->query('COMMIT');
            $inTx = false;

            foreach ($changedProducts as $pid) {
                wc_delete_product_transients($pid);
                clean_post_cache($pid);
            }

            return new \WP_REST_Response([
                'order' => (string) $order->get_id(),
                'took_stock' => $tookStock,
            ], 200);
        } catch (\Throwable $e) {
            if ($inTx) {
                $wpdb->query('ROLLBACK');
            }
            return self::madeMeanwhile($data['reference'])
                ?? new \WP_REST_Response(['error' => $e->getMessage()], 500);
        }
    }

    /**
     * The same request, sent again while the first was still under way, waits for that one's
     * locks and then finds its stock taken or its reference used: the answer is its order.
     */
    private static function madeMeanwhile(string $reference): ?\WP_REST_Response
    {
        global $wpdb;
        $table = self::tableName();
        $copy = $wpdb->get_row(
            $wpdb->prepare("SELECT wc_order_id, took_stock FROM {$table} WHERE reference = %s", $reference),
        );
        if ($copy === null) {
            return null;
        }
        return new \WP_REST_Response([
            'order' => (string) $copy->wc_order_id,
            'took_stock' => (bool) $copy->took_stock,
        ], 200);
    }

    public static function handleCancel(\WP_REST_Request $request): \WP_REST_Response
    {
        global $wpdb;
        self::ensureTable();

        $parsed = CopyWire::parseCancelRequest($request->get_body());
        if (!$parsed['ok']) {
            return new \WP_REST_Response(['error' => $parsed['error']], 422);
        }
        $putBack = $parsed['put_back'];
        $wcOrderId = (int) $request->get_param('id');
        $table = self::tableName();

        self::begin();
        $inTx = true;
        $changedProducts = [];

        try {
            $row = $wpdb->get_row(
                $wpdb->prepare(
                    "SELECT reference, wc_order_id, took_stock, taken_json, cancelled_at FROM {$table} WHERE wc_order_id = %d FOR UPDATE",
                    $wcOrderId,
                ),
            );
            self::throwIfRefused();
            if ($row === null) {
                $wpdb->query('ROLLBACK');
                $inTx = false;
                return new \WP_REST_Response(['error' => 'not_found'], 404);
            }
            if ($row->cancelled_at !== null) {
                $wpdb->query('COMMIT');
                $inTx = false;
                return new \WP_REST_Response(null, 204);
            }

            self::withoutEmailsAndAutoStock(static function () use ($wcOrderId): void {
                $order = wc_get_order($wcOrderId);
                if ($order) {
                    $order->set_status('cancelled', 'Cancelled by BorderTabby.');
                    $order->save();
                }
            });

            if ($putBack && (bool) $row->took_stock) {
                $taken = json_decode((string) $row->taken_json, true);
                if (is_array($taken)) {
                    /** @var array<int, int> $restoreById */
                    $restoreById = [];
                    foreach ($taken as $entry) {
                        if (is_array($entry) && isset($entry['product_id'], $entry['quantity'])) {
                            $pid = (int) $entry['product_id'];
                            $restoreById[$pid] = ($restoreById[$pid] ?? 0) + (int) $entry['quantity'];
                        }
                    }
                    ksort($restoreById, SORT_NUMERIC);
                    foreach ($restoreById as $pid => $qty) {
                        $stockRow = self::lockStockMeta($pid);
                        if ($stockRow['manage_stock'] === 'yes') {
                            self::setLockedStockMeta($pid, $stockRow['stock'] + $qty);
                            $changedProducts[] = $pid;
                        }
                    }
                }
            }

            $wpdb->update(
                $table,
                ['cancelled_at' => gmdate('Y-m-d H:i:s')],
                ['reference' => $row->reference],
                ['%s'],
                ['%s'],
            );
            self::throwIfRefused();

            $wpdb->query('COMMIT');
            $inTx = false;

            foreach ($changedProducts as $pid) {
                wc_delete_product_transients($pid);
                clean_post_cache($pid);
            }

            return new \WP_REST_Response(null, 204);
        } catch (\Throwable $e) {
            if ($inTx) {
                $wpdb->query('ROLLBACK');
            }
            return new \WP_REST_Response(['error' => $e->getMessage()], 500);
        }
    }

    /**
     * @param array<string, mixed> $data
     * @param list<array{product: \WC_Product, attributes: array<string, string>, line: array<string, mixed>}> $resolvedLines
     */
    private static function createWooOrder(array $data, array $resolvedLines, bool $tookStock): \WC_Order
    {
        return self::withoutEmailsAndAutoStock(static function () use ($data, $resolvedLines, $tookStock): \WC_Order {
            $order = wc_create_order([
                'status' => 'pending',
                'created_via' => 'bordertabby',
            ]);
            if (is_wp_error($order)) {
                throw new \RuntimeException($order->get_error_message());
            }

            $order->set_currency($data['currency']);
            $order->set_billing_first_name('BorderTabby');
            $order->set_billing_last_name('');
            $order->set_billing_company('BorderTabby');
            $order->set_billing_email(Admin::orderEmail());
            $order->set_billing_phone('');

            $to = $data['ships_to'];
            $order->set_shipping_first_name($to['name']);
            $order->set_shipping_last_name('');
            $order->set_shipping_address_1($to['line1']);
            $order->set_shipping_address_2($to['line2']);
            $order->set_shipping_city($to['city']);
            $order->set_shipping_state($to['region']);
            $order->set_shipping_postcode($to['postcode']);
            $order->set_shipping_country($to['country']);

            foreach ($resolvedLines as $entry) {
                $line = $entry['line'];
                $lineTotalMinor = (int) $line['price_minor'] * (int) $line['quantity'];
                $lineTotalMajor = Money::formatMajor($lineTotalMinor, $line['currency']);
                if ($lineTotalMajor === null) {
                    throw new \RuntimeException('unsupported currency ' . $line['currency']);
                }

                $item = new \WC_Order_Item_Product();
                $item->set_product($entry['product']);
                $item->set_name($line['name']);
                $item->set_quantity((int) $line['quantity']);
                $item->set_subtotal($lineTotalMajor);
                $item->set_total($lineTotalMajor);
                $item->set_subtotal_tax('0');
                $item->set_total_tax('0');
                foreach ($entry['attributes'] as $attrName => $attrValue) {
                    $item->add_meta_data($attrName, $attrValue, true);
                }
                $order->add_item($item);
            }

            $order->update_meta_data('_bordertabby_reference', $data['reference']);
            $order->update_meta_data('_bordertabby_order_number', $data['order_number']);
            $order->get_data_store()->set_stock_reduced($order->get_id(), $tookStock);
            $order->calculate_totals(false);
            $order->set_status(
                'processing',
                sprintf(
                    'BorderTabby order %s. Refunds, returns and shipping labels are handled on BorderTabby.',
                    $data['order_number'],
                ),
            );
            $order->save();

            return $order;
        });
    }

    /**
     * Starts a transaction that reads each row as it is at that moment. In MySQL's usual
     * isolation, MariaDB refuses to lock a row that changed since the transaction began
     * (error 1020), which two orders for the same product cause.
     */
    private static function begin(): void
    {
        global $wpdb;
        $wpdb->query('SET TRANSACTION ISOLATION LEVEL READ COMMITTED');
        $wpdb->query('START TRANSACTION');
    }

    /**
     * WordPress answers a failed query with nothing found and only notes the error.
     */
    private static function throwIfRefused(): void
    {
        global $wpdb;
        if ($wpdb->last_error !== '') {
            throw new \RuntimeException('database: ' . $wpdb->last_error);
        }
    }

    /**
     * Locks _manage_stock, _stock, and _stock_status for a product inside the active InnoDB transaction.
     *
     * @return array{manage_stock: string, stock: int, stock_status: string}
     */
    private static function lockStockMeta(int $productId): array
    {
        global $wpdb;
        $rows = $wpdb->get_results(
            $wpdb->prepare(
                "SELECT meta_key, meta_value FROM {$wpdb->postmeta}
                 WHERE post_id = %d AND meta_key IN ('_manage_stock', '_stock', '_stock_status')
                 ORDER BY meta_id ASC FOR UPDATE",
                $productId,
            ),
        );
        self::throwIfRefused();
        $meta = ['_manage_stock' => 'no', '_stock' => '0', '_stock_status' => 'outofstock'];
        if (is_array($rows)) {
            foreach ($rows as $row) {
                $meta[$row->meta_key] = (string) $row->meta_value;
            }
        }
        return [
            'manage_stock' => $meta['_manage_stock'],
            'stock' => (int) floor((float) $meta['_stock']),
            'stock_status' => $meta['_stock_status'],
        ];
    }

    /**
     * Updates _stock, _stock_status, and wc_product_meta_lookup inside the active InnoDB transaction.
     */
    private static function setLockedStockMeta(int $productId, int $newStock): void
    {
        global $wpdb;
        $status = $newStock > 0 ? 'instock' : 'outofstock';
        $wpdb->update(
            $wpdb->postmeta,
            ['meta_value' => (string) $newStock],
            ['post_id' => $productId, 'meta_key' => '_stock'],
            ['%s'],
            ['%d', '%s'],
        );
        self::throwIfRefused();
        $wpdb->update(
            $wpdb->postmeta,
            ['meta_value' => $status],
            ['post_id' => $productId, 'meta_key' => '_stock_status'],
            ['%s'],
            ['%d', '%s'],
        );
        self::throwIfRefused();
        $lookupTable = $wpdb->prefix . 'wc_product_meta_lookup';
        $wpdb->update(
            $lookupTable,
            ['stock_quantity' => $newStock, 'stock_status' => $status],
            ['product_id' => $productId],
            ['%d', '%s'],
            ['%d'],
        );
        self::throwIfRefused();
    }

    /**
     * Runs a callback with all WooCommerce order emails and automatic stock hooks disabled.
     *
     * @template T
     * @param callable(): T $callback
     * @return T
     */
    private static function withoutEmailsAndAutoStock(callable $callback)
    {
        $returnFalse = static fn (): bool => false;
        foreach (self::EMAIL_IDS as $emailId) {
            add_filter("woocommerce_email_enabled_{$emailId}", $returnFalse, 999);
        }
        add_filter('woocommerce_defer_transactional_emails', $returnFalse, 999);
        add_filter('woocommerce_can_reduce_order_stock', $returnFalse, 999);
        add_filter('woocommerce_can_restore_order_stock', $returnFalse, 999);

        try {
            return $callback();
        } finally {
            foreach (self::EMAIL_IDS as $emailId) {
                remove_filter("woocommerce_email_enabled_{$emailId}", $returnFalse, 999);
            }
            remove_filter('woocommerce_defer_transactional_emails', $returnFalse, 999);
            remove_filter('woocommerce_can_reduce_order_stock', $returnFalse, 999);
            remove_filter('woocommerce_can_restore_order_stock', $returnFalse, 999);
        }
    }
}
