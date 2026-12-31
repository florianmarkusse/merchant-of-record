<?php
declare(strict_types=1);

/**
 * OrderCopies::handleCreate against a database that refuses the stock lock, as MariaDB
 * does when another order changed the row (error 1020). WordPress reports a failed query
 * only in `$wpdb->last_error`. Required by run.php.
 */

require_once __DIR__ . '/../../php/Money.php';
require_once __DIR__ . '/../../php/CopyWire.php';
require_once __DIR__ . '/../src/Admin.php';
require_once __DIR__ . '/../src/OrderCopies.php';

final class WP_REST_Request
{
    public function __construct(private readonly string $body) {}

    public function get_body(): string
    {
        return $this->body;
    }
}

final class WP_REST_Response
{
    public function __construct(public readonly mixed $data, public readonly int $status) {}
}

final class RefusingDatabase
{
    public string $prefix = 'wp_';
    public string $postmeta = 'wp_postmeta';
    public string $last_error = '';
    /** @var list<string> */
    public array $queries = [];
    /** What another sending of the same request made, seen once this one is rolled back. */
    public ?object $madeMeanwhile = null;
    public bool $refusesLock = true;

    public function get_charset_collate(): string
    {
        return '';
    }

    public function query(string $sql): bool
    {
        $this->last_error = '';
        $this->queries[] = $sql;
        return true;
    }

    public function prepare(string $sql, mixed ...$values): string
    {
        return $sql;
    }

    public function get_row(string $sql): ?object
    {
        $rolledBack = in_array('ROLLBACK', $this->queries, true);
        $this->query($sql);
        return $rolledBack ? $this->madeMeanwhile : null;
    }

    /** @return list<object> */
    public function get_results(string $sql): array
    {
        $this->query($sql);
        if (!$this->refusesLock) {
            return [
                (object) ['meta_key' => '_manage_stock', 'meta_value' => 'yes'],
                (object) ['meta_key' => '_stock', 'meta_value' => '0'],
                (object) ['meta_key' => '_stock_status', 'meta_value' => 'outofstock'],
            ];
        }
        $this->last_error = "Record has changed since last read in table 'wp_postmeta'";
        return [];
    }
}

final class CountedProduct
{
    public function get_stock_managed_by_id(): int
    {
        return 14;
    }
}

function wc_get_product(int $id): CountedProduct
{
    return new CountedProduct();
}

function add_filter(string $name, callable $callback, int $priority): void {}
function remove_filter(string $name, callable $callback, int $priority): void {}

/** @var list<string> $ordersMade */
$ordersMade = [];
function wc_create_order(array $arguments): never
{
    global $ordersMade;
    $ordersMade[] = $arguments['created_via'];
    throw new RuntimeException('an order was made');
}

$request = new WP_REST_Request(json_encode([
    'reference' => 'r1',
    'order_number' => 'BT-1',
    'ships_to' => ['name' => 'Test Buyer', 'line1' => '1 Jalan Contoh', 'city' => 'Kuala Lumpur', 'country' => 'MY'],
    'lines' => [[
        'variant' => '14', 'name' => 'Tee', 'quantity' => 12,
        'price_minor' => 2900, 'currency' => 'SGD', 'takes_stock' => true,
    ]],
], JSON_THROW_ON_ERROR));
$wpdb = new RefusingDatabase();
$response = BorderTabby\WooCommerce\OrderCopies::handleCreate($request);
check($ordersMade === [], 'no order is made when the stock could not be locked');
check($response->status === 500, 'a refused stock lock is answered as a failure');
check(in_array('ROLLBACK', $wpdb->queries, true), 'a refused stock lock is rolled back');
$begin = array_search('START TRANSACTION', $wpdb->queries, true);
check(
    $wpdb->queries[$begin - 1] === 'SET TRANSACTION ISOLATION LEVEL READ COMMITTED',
    'the stock is read as it is once the lock is held',
);

foreach ([true, false] as $refusesLock) {
    $wpdb = new RefusingDatabase();
    $wpdb->refusesLock = $refusesLock;
    $wpdb->madeMeanwhile = (object) ['wc_order_id' => '77', 'took_stock' => '1'];
    $response = BorderTabby\WooCommerce\OrderCopies::handleCreate($request);
    check(
        $response->status === 200 && $response->data === ['order' => '77', 'took_stock' => true],
        "a request overtaken by its first sending gets that one's order",
    );
}
