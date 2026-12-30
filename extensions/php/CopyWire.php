<?php
declare(strict_types=1);

namespace BorderTabby\Protocol;

/**
 * Shared wire contract for BorderTabby order copies sent to a shop extension
 * (docs/design-in-shop.md §4).
 */
final class CopyWire
{
    public const WRITE_KEY_HEADER = 'BorderTabby-Write-Key';

    public static function isAuthorized(string $storedKey, string $givenKey): bool
    {
        if ($storedKey === '' || $givenKey === '') {
            return false;
        }
        return hash_equals($storedKey, $givenKey);
    }

    /**
     * Validates a POST /orders payload.
     *
     * @return array{ok: true, data: array<string, mixed>}|array{ok: false, error: string}
     */
    public static function parseCreateRequest(string $rawBody): array
    {
        $decoded = json_decode($rawBody, true);
        if (!is_array($decoded)) {
            return ['ok' => false, 'error' => 'body is not a JSON object'];
        }
        $reference = $decoded['reference'] ?? null;
        $orderNumber = $decoded['order_number'] ?? null;
        $shipsTo = $decoded['ships_to'] ?? null;
        $lines = $decoded['lines'] ?? null;

        if (!is_string($reference) || $reference === '' || strlen($reference) > 64) {
            return ['ok' => false, 'error' => 'missing or invalid reference'];
        }
        if (!is_string($orderNumber) || $orderNumber === '') {
            return ['ok' => false, 'error' => 'missing order_number'];
        }
        if (!is_array($shipsTo)) {
            return ['ok' => false, 'error' => 'missing ships_to'];
        }
        foreach (['name', 'line1', 'city', 'country'] as $required) {
            if (!isset($shipsTo[$required]) || !is_string($shipsTo[$required]) || $shipsTo[$required] === '') {
                return ['ok' => false, 'error' => "missing ships_to.{$required}"];
            }
        }
        if (!is_array($lines) || count($lines) === 0) {
            return ['ok' => false, 'error' => 'missing lines'];
        }

        $currency = null;
        foreach ($lines as $i => $line) {
            if (!is_array($line)) {
                return ['ok' => false, 'error' => "line {$i} is not an object"];
            }
            if (!isset($line['variant']) || !is_string($line['variant']) || $line['variant'] === '') {
                return ['ok' => false, 'error' => "line {$i} missing variant"];
            }
            if (!isset($line['name']) || !is_string($line['name'])) {
                return ['ok' => false, 'error' => "line {$i} missing name"];
            }
            if (!isset($line['quantity']) || !is_int($line['quantity']) || $line['quantity'] <= 0) {
                return ['ok' => false, 'error' => "line {$i} invalid quantity"];
            }
            if (!isset($line['price_minor']) || !is_int($line['price_minor']) || $line['price_minor'] < 0) {
                return ['ok' => false, 'error' => "line {$i} invalid price_minor"];
            }
            if (!isset($line['currency']) || !is_string($line['currency']) || Money::exponent($line['currency']) === null) {
                return ['ok' => false, 'error' => "line {$i} unsupported currency"];
            }
            if ($currency === null) {
                $currency = $line['currency'];
            } elseif ($currency !== $line['currency']) {
                return ['ok' => false, 'error' => 'mixed currencies in one order'];
            }
            if (!isset($line['takes_stock']) || !is_bool($line['takes_stock'])) {
                return ['ok' => false, 'error' => "line {$i} invalid takes_stock"];
            }
        }

        return [
            'ok' => true,
            'data' => [
                'reference' => $reference,
                'order_number' => $orderNumber,
                'currency' => $currency,
                'ships_to' => [
                    'name' => $shipsTo['name'],
                    'line1' => $shipsTo['line1'],
                    'line2' => isset($shipsTo['line2']) && is_string($shipsTo['line2']) ? $shipsTo['line2'] : '',
                    'city' => $shipsTo['city'],
                    'region' => isset($shipsTo['region']) && is_string($shipsTo['region']) ? $shipsTo['region'] : '',
                    'postcode' => isset($shipsTo['postcode']) && is_string($shipsTo['postcode']) ? $shipsTo['postcode'] : '',
                    'country' => $shipsTo['country'],
                ],
                'lines' => $lines,
            ],
        ];
    }

    /**
     * Validates a POST /orders/{id}/cancel payload.
     *
     * @return array{ok: true, put_back: bool}|array{ok: false, error: string}
     */
    public static function parseCancelRequest(string $rawBody): array
    {
        $decoded = json_decode($rawBody, true);
        if (!is_array($decoded) || !isset($decoded['put_back']) || !is_bool($decoded['put_back'])) {
            return ['ok' => false, 'error' => 'missing boolean put_back'];
        }
        return ['ok' => true, 'put_back' => $decoded['put_back']];
    }
}
