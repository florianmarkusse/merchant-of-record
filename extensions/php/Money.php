<?php
declare(strict_types=1);

namespace BorderTabby\Protocol;

/**
 * Minor-unit exponent table matching mor.money.currency.exponent (AGENTS.md).
 * Integer arithmetic only; never float.
 */
final class Money
{
    /** @var array<string, int> */
    private const EXPONENTS = [
        'VND' => 0,
        'IDR' => 0,
        'JPY' => 0,
        'KRW' => 0,
        'SGD' => 2,
        'MYR' => 2,
        'THB' => 2,
        'PHP' => 2,
        'USD' => 2,
        'EUR' => 2,
        'GBP' => 2,
        'AUD' => 2,
        'NZD' => 2,
        'CAD' => 2,
        'CHF' => 2,
    ];

    public static function exponent(string $currency): ?int
    {
        return self::EXPONENTS[$currency] ?? null;
    }

    /**
     * Formats an integer minor-unit amount as a decimal major-unit string.
     */
    public static function formatMajor(int $amountMinor, string $currency): ?string
    {
        $exp = self::exponent($currency);
        if ($exp === null) {
            return null;
        }
        $negative = $amountMinor < 0;
        $abs = abs($amountMinor);
        if ($exp === 0) {
            return ($negative ? '-' : '') . (string) $abs;
        }
        $factor = 10 ** $exp;
        $whole = intdiv($abs, $factor);
        $frac = str_pad((string) ($abs % $factor), $exp, '0', STR_PAD_LEFT);
        return ($negative ? '-' : '') . $whole . '.' . $frac;
    }
}
