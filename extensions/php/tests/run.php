<?php
declare(strict_types=1);

require_once __DIR__ . '/../Signing.php';
require_once __DIR__ . '/../CheckoutClient.php';
require_once __DIR__ . '/../Money.php';
require_once __DIR__ . '/../CopyWire.php';

use BorderTabby\Protocol\CheckoutClient;
use BorderTabby\Protocol\CopyWire;
use BorderTabby\Protocol\HttpResponse;
use BorderTabby\Protocol\Money;
use BorderTabby\Protocol\SessionState;
use BorderTabby\Protocol\Signing;

$failures = 0;

function check(bool $condition, string $label): void
{
    global $failures;
    if (!$condition) {
        fwrite(STDERR, "FAIL: {$label}\n");
        $failures++;
    }
}

// 1. Signing against extensions/protocol/signed_requests.json
$vectorsPath = __DIR__ . '/../../protocol/signed_requests.json';
$vectors = json_decode((string) file_get_contents($vectorsPath), true, 512, JSON_THROW_ON_ERROR);
check(is_array($vectors) && count($vectors) >= 3, 'signed_requests.json has vectors');

foreach ($vectors as $i => $v) {
    $headers = Signing::headers($v['key'], $v['method'], $v['path'], $v['body']);
    check($headers !== null, "vector {$i} key parsed");
    check(($headers[Signing::SHOP_HEADER] ?? '') === $v['shop'], "vector {$i} shop header");
    check(($headers[Signing::SIGNATURE_HEADER] ?? '') === $v['signature'], "vector {$i} signature");
}

check(Signing::parseKey('invalid') === null, 'parseKey rejects missing dot');
check(Signing::parseKey('other_123.secret') === null, 'parseKey rejects non-shop prefix');
check(Signing::parseKey('shop_123.') === null, 'parseKey rejects empty secret');

// 2. Money formatting (zero-decimal and two-decimal, integer only)
check(Money::formatMajor(890000, 'VND') === '890000', 'VND 0-decimal');
check(Money::formatMajor(150000, 'IDR') === '150000', 'IDR 0-decimal');
check(Money::formatMajor(1250, 'SGD') === '12.50', 'SGD 2-decimal');
check(Money::formatMajor(5, 'USD') === '0.05', 'USD leading zero cents');
check(Money::formatMajor(0, 'EUR') === '0.00', 'EUR zero');
check(Money::formatMajor(100, 'XXX') === null, 'unknown currency rejected');

// 3. CopyWire auth & validation
check(!CopyWire::isAuthorized('', 'abc'), 'empty stored key rejected');
check(!CopyWire::isAuthorized('abc', ''), 'empty given key rejected');
check(!CopyWire::isAuthorized('abc', 'abd'), 'wrong key rejected');
check(CopyWire::isAuthorized('secret-key-1', 'secret-key-1'), 'matching key accepted');

$validCreate = json_encode([
    'reference' => 'copy-1',
    'order_number' => 'ord_123',
    'ships_to' => [
        'name' => 'A Buyer',
        'line1' => '1 Orchard Rd',
        'line2' => null,
        'city' => 'Singapore',
        'region' => null,
        'postcode' => '238823',
        'country' => 'SG',
    ],
    'lines' => [
        [
            'variant' => '19&Size=M',
            'name' => 'Linen shirt',
            'quantity' => 2,
            'price_minor' => 2500,
            'currency' => 'SGD',
            'takes_stock' => true,
        ],
    ],
], JSON_THROW_ON_ERROR);
$parsed = CopyWire::parseCreateRequest($validCreate);
check($parsed['ok'] === true, 'valid create request parsed');
check($parsed['data']['currency'] === 'SGD', 'create request currency extracted');

$badCreate = CopyWire::parseCreateRequest('{"reference": "x"}');
check($badCreate['ok'] === false, 'incomplete create request rejected');

$validCancel = CopyWire::parseCancelRequest('{"put_back": true}');
check($validCancel['ok'] === true && $validCancel['put_back'] === true, 'valid cancel request');
check(CopyWire::parseCancelRequest('{"put_back": "yes"}')['ok'] === false, 'non-bool put_back rejected');

// 4. CheckoutClient retry idempotency
$state = new SessionState();
$save = static function (SessionState $s) use (&$state): void {
    $state = $s;
};
$seq = 0;
$nextId = static function () use (&$seq): string {
    $seq++;
    return 'req-0000000' . $seq;
};
$seenIds = [];
$failOnce = static function (string $method, string $url, array $headers, string $body) use (&$seenIds): HttpResponse {
    $decoded = json_decode($body, true, 512, JSON_THROW_ON_ERROR);
    $seenIds[] = $decoded['request'];
    if (count($seenIds) === 1) {
        return new HttpResponse(0, '', true);
    }
    return new HttpResponse(200, '{"checkout":"cs_1","address":"https://mor.example/c/cs_1"}');
};

$key = $vectors[0]['key'];
$lines = [['variant' => 'p-1', 'quantity' => 1]];
$first = CheckoutClient::buyAbroad($key, 'https://mor.example', $lines, 'SG', 'https://shop/cart', $state, $failOnce, $save, $nextId);
check($first->redirectTo === null && str_contains($first->message, 'Please try again'), 'network error asks to try again');
$second = CheckoutClient::buyAbroad($key, 'https://mor.example', $lines, 'SG', 'https://shop/cart', $state, $failOnce, $save, $nextId);
check($second->redirectTo === 'https://mor.example/c/cs_1', 'retry succeeds');
check($seenIds[0] === $seenIds[1], 'retry reuses same request id');
check($state->checkoutId === 'cs_1' && $state->pendingPayload === null, 'state stores checkout and clears pending');

check($state->checkoutAddress === 'https://mor.example/c/cs_1' && $state->checkoutLines === $lines, 'state keeps the address and the lines');
check(SessionState::fromArray($state->toArray()) == $state, 'state survives the platform session');
check(SessionState::fromArray('nonsense') == new SessionState(), 'a session without a state gives an empty one');

// 5. A second press, and the thank-you page
$says = static fn (string $standing): callable =>
    static fn (string $method, string $url, array $headers, string $body): HttpResponse =>
        new HttpResponse(200, json_encode(['state' => $standing], JSON_THROW_ON_ERROR));
$press = static fn (callable $send, array $details = []): ?string => CheckoutClient::buyAbroad(
    $key, 'https://mor.example', $lines, 'th', 'https://shop/cart', $state, $send, $save, $nextId, 'https://shop/thanks', $details,
)->redirectTo;
check($press($says('open')) === 'https://mor.example/c/cs_1?country=TH', 'an open checkout is shown again');
check($press($says('paying'), ['name' => 'A']) === 'https://mor.example/c/cs_1', 'a paying one is, whatever was typed');
check($press($says('paid')) === 'https://shop/thanks', 'a paid one leads to the thank-you page');
check($press($says('something new')) === null, 'an unknown standing makes no new checkout');

$refuse = static fn (string $method, string $url, array $headers, string $body): HttpResponse => $method === 'GET'
    ? new HttpResponse(404, '{}')
    : new HttpResponse(422, '{"error":"too_heavy","message":"Too much.","lines":[]}');
check($press($refuse, ['name' => 'Made-up Buyer']) === null, 'a refusal leads nowhere');
check(!str_contains(json_encode($state->toArray(), JSON_THROW_ON_ERROR), 'Made-up'), 'nothing typed is kept after a refusal');

if ($failures > 0) {
    fwrite(STDERR, "{$failures} failure(s) in PHP protocol tests\n");
    exit(1);
}
echo "OK: PHP protocol tests passed\n";
