<?php
declare(strict_types=1);

/**
 * Line-delimited JSON stdio bridge for tests/extension/test_protocol.py.
 * Lets Python drive the real PHP CheckoutClient + Signing against the in-process
 * BorderTabby ASGI app with zero threads and zero sockets.
 *
 * Commands from Python (stdin):
 *   {"op": "set_key", "key": "..."}
 *   {"op": "fill_cart", "lines": [{"variant": "...", "quantity": 1}]}
 *   {"op": "buy_abroad", "cart": "...", "country": "SG", "details": {"name": "..."}}
 *   {"op": "countries", "now": 1700000000}
 *   {"op": "look_at_cart", "cart": "..."}
 *
 * While executing any but set_key and fill_cart, PHP may emit an HTTP request on stdout:
 *   {"http": {"method": "POST", "url": "...", "headers": {...}, "body": "..."}}
 * Python answers on stdin with:
 *   {"status": 200, "body": "...", "network_error": false}
 *
 * When finished, PHP emits:
 *   {"done": ...}
 */

require_once __DIR__ . '/../Signing.php';
require_once __DIR__ . '/../CheckoutClient.php';

use BorderTabby\Protocol\CheckoutClient;
use BorderTabby\Protocol\HttpResponse;
use BorderTabby\Protocol\KeptCountries;
use BorderTabby\Protocol\SessionState;

$baseUrl = $argv[1] ?? 'http://mor';
$cartBase = $argv[2] ?? 'https://linen.example/cart';
$key = '';
$nextCartId = 1;
$kept = new KeptCountries();

/** @var array<string, array{lines: list<array{variant: string, quantity: int}>, state: SessionState}> */
$carts = [];

$emit = static function (array $message): void {
    fwrite(STDOUT, json_encode($message, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR) . "\n");
    fflush(STDOUT);
};

$readLine = static function (): ?array {
    $line = fgets(STDIN);
    if ($line === false) {
        return null;
    }
    $decoded = json_decode($line, true, 512, JSON_THROW_ON_ERROR);
    if (!is_array($decoded)) {
        throw new RuntimeException('expected JSON object on stdin');
    }
    return $decoded;
};

$sendHttp = static function (string $method, string $url, array $headers, string $body) use ($emit, $readLine): HttpResponse {
    $emit([
        'http' => [
            'method' => $method,
            'url' => $url,
            'headers' => $headers,
            'body' => $body,
        ],
    ]);
    $reply = $readLine();
    if ($reply === null) {
        return new HttpResponse(0, '', true);
    }
    return new HttpResponse(
        (int) ($reply['status'] ?? 0),
        (string) ($reply['body'] ?? ''),
        (bool) ($reply['network_error'] ?? false),
    );
};

while (($cmd = $readLine()) !== null) {
    $op = $cmd['op'] ?? '';
    if ($op === 'set_key') {
        $key = (string) ($cmd['key'] ?? '');
        $kept = new KeptCountries();
        $emit(['done' => true]);
    } elseif ($op === 'fill_cart') {
        $cartUrl = $cartBase . '/' . $nextCartId;
        $nextCartId++;
        $lines = [];
        foreach (($cmd['lines'] ?? []) as $line) {
            $lines[] = [
                'variant' => (string) $line['variant'],
                'quantity' => (int) $line['quantity'],
            ];
        }
        $carts[$cartUrl] = [
            'lines' => $lines,
            'state' => new SessionState(),
        ];
        $emit(['done' => ['cart' => $cartUrl]]);
    } elseif ($op === 'buy_abroad') {
        $cartUrl = (string) ($cmd['cart'] ?? '');
        $country = (string) ($cmd['country'] ?? '');
        if (!isset($carts[$cartUrl])) {
            $emit(['done' => ['leads_to' => null, 'says' => 'unknown cart']]);
            continue;
        }
        $saveState = static function (SessionState $newState) use (&$carts, $cartUrl): void {
            // Through what a platform's session holds.
            $stored = json_decode(json_encode($newState->toArray(), JSON_THROW_ON_ERROR), true, 512, JSON_THROW_ON_ERROR);
            $carts[$cartUrl]['state'] = SessionState::fromArray($stored);
        };
        $result = CheckoutClient::buyAbroad(
            $key,
            $baseUrl,
            $carts[$cartUrl]['lines'],
            $country,
            $cartUrl,
            $carts[$cartUrl]['state'],
            $sendHttp,
            $saveState,
            static fn (): string => CheckoutClient::randomRequestId(),
            null,
            (array) ($cmd['details'] ?? []),
        );
        $parts = array_filter(
            array_merge([$result->message], $result->lineMessages),
            static fn (string $s): bool => $s !== '',
        );
        $emit([
            'done' => [
                'leads_to' => $result->redirectTo,
                'says' => implode("\n", $parts),
            ],
        ]);
    } elseif ($op === 'countries') {
        $saveKept = static function (KeptCountries $newKept) use (&$kept): void {
            $kept = $newKept;
        };
        $countries = CheckoutClient::countries($key, $baseUrl, $kept, (int) $cmd['now'], $sendHttp, $saveKept);
        $emit(['done' => ['countries' => $countries]]);
    } elseif ($op === 'look_at_cart') {
        $cartUrl = (string) ($cmd['cart'] ?? '');
        if (!isset($carts[$cartUrl])) {
            $emit(['done' => ['text' => '']]);
            continue;
        }
        $saveState = static function (SessionState $newState) use (&$carts, $cartUrl): void {
            $carts[$cartUrl]['state'] = $newState;
        };
        $standing = CheckoutClient::checkCart(
            $key,
            $baseUrl,
            $carts[$cartUrl]['state'],
            $sendHttp,
            $saveState,
        );
        if ($standing->emptyCart) {
            $carts[$cartUrl]['lines'] = [];
        }
        $linesText = [];
        foreach ($carts[$cartUrl]['lines'] as $line) {
            $linesText[] = $line['variant'] . ' x ' . $line['quantity'];
        }
        if ($standing->notice !== '') {
            $linesText[] = $standing->notice;
        }
        $emit(['done' => ['text' => implode("\n", $linesText)]]);
    } else {
        throw new RuntimeException("unknown op: {$op}");
    }
}
