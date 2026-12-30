<?php
declare(strict_types=1);

namespace BorderTabby\Protocol;

/**
 * Result of an HTTP call made by an extension's platform transport.
 */
final class HttpResponse
{
    public function __construct(
        public readonly int $status,
        public readonly string $body,
        public readonly bool $networkError = false,
    ) {}
}

/**
 * Extension session state kept per buyer cart.
 */
final class SessionState
{
    public function __construct(
        public readonly ?string $pendingRequest = null,
        public readonly ?string $pendingPayload = null,
        public readonly ?string $checkoutId = null,
    ) {}
}

/**
 * Outcome of pressing "Buy from abroad" in the shop's cart.
 */
final class BuyResult
{
    /**
     * @param list<string> $lineMessages
     */
    public function __construct(
        public readonly ?string $redirectTo,
        public readonly string $message,
        public readonly array $lineMessages,
        public readonly int $httpStatus,
    ) {}
}

/**
 * Outcome of checking an open checkout when the buyer returns to the cart.
 */
final class CartStanding
{
    public function __construct(
        public readonly bool $emptyCart,
        public readonly string $notice,
    ) {}
}

/**
 * Platform-independent client for BorderTabby's in-shop checkout protocol
 * (docs/design-in-shop.md §2).
 */
final class CheckoutClient
{
    public const CHECKOUTS_PATH = '/extension/v1/checkouts';
    public const NO_ANSWER = 'Buying from abroad does not work at the moment. Please try again.';
    public const TRY_LATER = 'Buying from abroad does not work at the moment. Please try again later.';

    /**
     * Starts or retries a BorderTabby checkout for the current cart.
     *
     * @param list<array{variant: string, quantity: int}> $lines
     * @param callable(string, string, array<string, string>, string): HttpResponse $send
     *        fn(method, url, headers, body): HttpResponse
     * @param callable(SessionState): void $saveState
     * @param callable(): string $newRequestId
     */
    public static function buyAbroad(
        string $key,
        string $baseUrl,
        array $lines,
        string $country,
        string $cartUrl,
        SessionState $state,
        callable $send,
        callable $saveState,
        callable $newRequestId,
    ): BuyResult {
        $parsedKey = Signing::parseKey($key);
        if ($parsedKey === null) {
            return new BuyResult(null, self::TRY_LATER, [], 401);
        }

        $normalizedCountry = strtoupper(trim($country));
        $normalizedLines = [];
        foreach ($lines as $line) {
            $normalizedLines[] = [
                'variant' => (string) $line['variant'],
                'quantity' => (int) $line['quantity'],
            ];
        }

        $payloadForCompare = self::encodeCheckoutBody(
            $state->pendingRequest ?? '',
            $normalizedLines,
            $normalizedCountry,
            $cartUrl,
        );

        if ($state->pendingRequest !== null && $state->pendingPayload === $payloadForCompare) {
            $requestId = $state->pendingRequest;
            $body = $payloadForCompare;
        } else {
            $requestId = $newRequestId();
            $body = self::encodeCheckoutBody(
                $requestId,
                $normalizedLines,
                $normalizedCountry,
                $cartUrl,
            );
            $state = new SessionState($requestId, $body, $state->checkoutId);
            $saveState($state);
        }

        $headers = Signing::headers($key, 'POST', self::CHECKOUTS_PATH, $body);
        if ($headers === null) {
            return new BuyResult(null, self::TRY_LATER, [], 401);
        }
        $headers['Content-Type'] = 'application/json';

        $url = rtrim($baseUrl, '/') . self::CHECKOUTS_PATH;
        $response = $send('POST', $url, $headers, $body);

        if ($response->networkError || $response->status >= 500 || $response->status === 0) {
            return new BuyResult(null, self::NO_ANSWER, [], 503);
        }

        $decoded = json_decode($response->body, true);
        if ($response->status === 200 && is_array($decoded)) {
            $checkout = $decoded['checkout'] ?? null;
            $address = $decoded['address'] ?? null;
            if (is_string($checkout) && $checkout !== '' && is_string($address) && $address !== '') {
                $saveState(new SessionState($state->pendingRequest, null, $checkout));
                return new BuyResult($address, '', [], 303);
            }
            return new BuyResult(null, self::NO_ANSWER, [], 503);
        }

        // Answered with a 4xx refusal: this request is over, so clear pending payload.
        $saveState(new SessionState($state->pendingRequest, null, $state->checkoutId));

        $message = self::TRY_LATER;
        $lineMessages = [];
        if (is_array($decoded)) {
            if (isset($decoded['message']) && is_string($decoded['message']) && $decoded['message'] !== '') {
                $message = $decoded['message'];
            }
            if (isset($decoded['lines']) && is_array($decoded['lines'])) {
                foreach ($decoded['lines'] as $lineError) {
                    if (
                        is_array($lineError)
                        && isset($lineError['message'])
                        && is_string($lineError['message'])
                        && $lineError['message'] !== ''
                    ) {
                        $lineMessages[] = $lineError['message'];
                    }
                }
            }
        }
        return new BuyResult(null, $message, $lineMessages, 409);
    }

    /**
     * Checks whether a buyer's open checkout was paid when they return to the cart.
     *
     * @param callable(string, string, array<string, string>, string): HttpResponse $send
     * @param callable(SessionState): void $saveState
     */
    public static function checkCart(
        string $key,
        string $baseUrl,
        SessionState $state,
        callable $send,
        callable $saveState,
    ): CartStanding {
        if ($state->checkoutId === null || $state->checkoutId === '') {
            return new CartStanding(false, '');
        }
        $path = self::CHECKOUTS_PATH . '/' . rawurlencode($state->checkoutId);
        $headers = Signing::headers($key, 'GET', $path, '');
        if ($headers === null) {
            return new CartStanding(false, '');
        }

        $url = rtrim($baseUrl, '/') . $path;
        $response = $send('GET', $url, $headers, '');
        if ($response->networkError || $response->status !== 200) {
            return new CartStanding(false, '');
        }

        $decoded = json_decode($response->body, true);
        if (!is_array($decoded) || !isset($decoded['state']) || !is_string($decoded['state'])) {
            return new CartStanding(false, '');
        }

        $standing = $decoded['state'];
        if ($standing === 'paid') {
            $saveState(new SessionState($state->pendingRequest, $state->pendingPayload, null));
            return new CartStanding(true, 'Thank you: your order is paid.');
        }
        if ($standing === 'over') {
            $saveState(new SessionState($state->pendingRequest, $state->pendingPayload, null));
            return new CartStanding(false, '');
        }
        return new CartStanding(false, '');
    }

    /**
     * Generates a random URL-safe request id matching ^[A-Za-z0-9_-]{8,64}$.
     */
    public static function randomRequestId(): string
    {
        return rtrim(strtr(base64_encode(random_bytes(18)), '+/', '-_'), '=');
    }

    /**
     * @param list<array{variant: string, quantity: int}> $lines
     */
    private static function encodeCheckoutBody(
        string $requestId,
        array $lines,
        string $country,
        string $cartUrl,
    ): string {
        return json_encode(
            [
                'request' => $requestId,
                'lines' => $lines,
                'country' => $country,
                'cart_url' => $cartUrl,
            ],
            JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR,
        );
    }
}
