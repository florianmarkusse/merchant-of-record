<?php
declare(strict_types=1);

namespace BorderTabby\Protocol;

/**
 * Signs requests from a shop extension to BorderTabby (docs/design-in-shop.md §2).
 * Verified against extensions/protocol/signed_requests.json.
 */
final class Signing
{
    public const SHOP_HEADER = 'BorderTabby-Shop';
    public const SIGNATURE_HEADER = 'BorderTabby-Signature';

    /**
     * Parses a merchant's selling key ("shop_<hex>.<secret>").
     *
     * @return array{shop: string, secret: string}|null
     */
    public static function parseKey(string $key): ?array
    {
        $key = trim($key);
        $dot = strpos($key, '.');
        if ($dot === false) {
            return null;
        }
        $shop = substr($key, 0, $dot);
        $secret = substr($key, $dot + 1);
        if ($shop === '' || $secret === '' || !str_starts_with($shop, 'shop_')) {
            return null;
        }
        return ['shop' => $shop, 'secret' => $secret];
    }

    /**
     * Computes HMAC-SHA256 in lowercase hex over METHOD\nPATH\nBODY.
     */
    public static function signature(string $secret, string $method, string $path, string $body): string
    {
        $payload = $method . "\n" . $path . "\n" . $body;
        return hash_hmac('sha256', $payload, $secret);
    }

    /**
     * Returns the signed HTTP headers for a request, or null if the key is invalid.
     *
     * @return array<string, string>|null
     */
    public static function headers(string $key, string $method, string $path, string $body): ?array
    {
        $parsed = self::parseKey($key);
        if ($parsed === null) {
            return null;
        }
        return [
            self::SHOP_HEADER => $parsed['shop'],
            self::SIGNATURE_HEADER => self::signature($parsed['secret'], $method, $path, $body),
        ];
    }
}
