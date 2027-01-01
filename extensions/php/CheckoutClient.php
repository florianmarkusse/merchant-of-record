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
 * What a shop keeps of one buyer's checkout, in the buyer's own session.
 *
 * `pendingPayload` is a request without an answer yet. It may hold the buyer's details, so
 * it goes as soon as an answer came. The rest is of the last checkout we answered with.
 */
final class SessionState
{
    /**
     * @param list<array{variant: string, quantity: int}> $checkoutLines what it was for
     */
    public function __construct(
        public readonly ?string $pendingRequest = null,
        public readonly ?string $pendingPayload = null,
        public readonly ?string $checkoutId = null,
        public readonly ?string $checkoutAddress = null,
        public readonly array $checkoutLines = [],
    ) {}

    /** The same without its checkout. */
    public function withoutCheckout(): self
    {
        return new self($this->pendingRequest, $this->pendingPayload);
    }

    /** The same without the request that waited for an answer. */
    public function answered(): self
    {
        return new self(null, null, $this->checkoutId, $this->checkoutAddress, $this->checkoutLines);
    }

    /**
     * @return array<string, mixed> for the platform's session
     */
    public function toArray(): array
    {
        return [
            'pending_request' => $this->pendingRequest,
            'pending_payload' => $this->pendingPayload,
            'checkout_id' => $this->checkoutId,
            'checkout_address' => $this->checkoutAddress,
            'checkout_lines' => $this->checkoutLines,
        ];
    }

    /** From the platform's session, whatever it holds. */
    public static function fromArray(mixed $raw): self
    {
        if (!is_array($raw)) {
            return new self();
        }
        $text = static fn (string $name): ?string =>
            isset($raw[$name]) && is_string($raw[$name]) ? $raw[$name] : null;
        $lines = [];
        foreach (is_array($raw['checkout_lines'] ?? null) ? $raw['checkout_lines'] : [] as $line) {
            if (is_array($line) && isset($line['variant'], $line['quantity'])) {
                $lines[] = ['variant' => (string) $line['variant'], 'quantity' => (int) $line['quantity']];
            }
        }
        return new self(
            $text('pending_request'),
            $text('pending_payload'),
            $text('checkout_id'),
            $text('checkout_address'),
            $lines,
        );
    }
}

/**
 * The countries BorderTabby sells into, as last heard, kept for the whole shop.
 * With a new selling key a shop starts from an empty one, so that it asks at once.
 */
final class KeptCountries
{
    /**
     * @param list<string> $countries
     * @param int $askAgainAt Unix time
     */
    public function __construct(
        public readonly array $countries = [],
        public readonly int $askAgainAt = 0,
    ) {}
}

/**
 * Where a buyer who goes on to pay has to go, or why it stays at the cart.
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
    public const COUNTRIES_PATH = '/extension/v1/countries';
    public const NO_ANSWER = 'Buying from abroad does not work at the moment. Please try again.';
    public const TRY_LATER = 'Buying from abroad does not work at the moment. Please try again later.';

    private const COUNTRIES_KEPT_SECONDS = 3600;
    private const ASK_AGAIN_SECONDS = 300;
    private const DETAILS = ['name', 'email', 'phone', 'line1', 'line2', 'city', 'region', 'postcode'];

    /**
     * Where our checkout takes the place of the shop's own. We are asked once the list is an
     * hour old, and without an answer the shop goes on with the one it has.
     *
     * @param callable(string, string, array<string, string>, string): HttpResponse $send
     *        gives up after two seconds, as a page of the shop waits for it
     * @param callable(KeptCountries): void $save
     * @return list<string>
     */
    public static function countries(
        string $key,
        string $baseUrl,
        KeptCountries $kept,
        int $now,
        callable $send,
        callable $save,
    ): array {
        if ($now < $kept->askAgainAt) {
            return $kept->countries;
        }
        $headers = Signing::headers($key, 'GET', self::COUNTRIES_PATH, '');
        if ($headers === null) {
            return [];
        }
        $response = $send('GET', rtrim($baseUrl, '/') . self::COUNTRIES_PATH, $headers, '');
        $heard = self::countriesIn($response);
        if ($heard !== null) {
            $save(new KeptCountries($heard, $now + self::COUNTRIES_KEPT_SECONDS));
            return $heard;
        }
        $countries = !$response->networkError && $response->status === 401 ? [] : $kept->countries;
        $save(new KeptCountries($countries, $now + self::ASK_AGAIN_SECONDS));
        return $countries;
    }

    /**
     * @return list<string>|null null when this is no list
     */
    private static function countriesIn(HttpResponse $response): ?array
    {
        if ($response->networkError || $response->status !== 200) {
            return null;
        }
        $decoded = json_decode($response->body, true);
        if (!is_array($decoded) || !is_array($decoded['countries'] ?? null)) {
            return null;
        }
        $countries = [];
        foreach ($decoded['countries'] as $country) {
            if (!is_string($country)) {
                return null;
            }
            $countries[] = $country;
        }
        return $countries;
    }

    /**
     * Leads a buyer to our checkout: to the one it has, or to a new one
     * (docs/design-in-shop.md §2, "Which checkout a buyer gets", "A second press").
     *
     * @param list<array{variant: string, quantity: int}> $lines
     * @param callable(string, string, array<string, string>, string): HttpResponse $send
     *        fn(method, url, headers, body): HttpResponse
     * @param callable(SessionState): void $saveState
     * @param callable(): string $newRequestId
     * @param string|null $thankYouUrl the shop's own page for a buyer who paid
     * @param array<string, string> $details what the buyer just typed in the shop's form,
     *        by the names in DETAILS; empty when it typed nothing new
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
        ?string $thankYouUrl = null,
        array $details = [],
    ): BuyResult {
        $wanted = ['lines' => [], 'country' => strtoupper(trim($country)), 'cart_url' => $cartUrl];
        foreach ($lines as $line) {
            $wanted['lines'][] = [
                'variant' => (string) $line['variant'],
                'quantity' => (int) $line['quantity'],
            ];
        }
        if ($thankYouUrl !== null) {
            $wanted['thank_you_url'] = $thankYouUrl;
        }
        $typed = self::typed($details);

        if ($state->checkoutId !== null && $state->checkoutAddress !== null) {
            $asked = self::ask($key, $baseUrl, 'GET', self::CHECKOUTS_PATH . '/' . rawurlencode($state->checkoutId), '', $send);
            $standing = self::standingIn($asked);
            if ($standing === null) {
                // Without an answer a new checkout could be a second one to pay.
                return self::isUnanswered($asked) || $asked?->status === 200
                    ? new BuyResult(null, self::NO_ANSWER, [], 503)
                    : new BuyResult(null, self::TRY_LATER, [], 401);
            }
            if ($standing === 'paying') {
                return new BuyResult($state->checkoutAddress, '', [], 303);
            }
            if ($standing === 'paid') {
                return new BuyResult($thankYouUrl ?? $cartUrl, '', [], 303);
            }
            if ($standing === 'over') {
                $state = $state->withoutCheckout();
                $saveState($state);
            } elseif ($typed === [] && $state->checkoutLines === $wanted['lines']) {
                $address = $state->checkoutAddress . '?country=' . rawurlencode($wanted['country']);
                return new BuyResult($address, '', [], 303);
            }
        }

        if (!self::isPending($state, $wanted, $typed)) {
            $requestId = $newRequestId();
            $body = ['request' => $requestId] + $wanted;
            if ($typed !== []) {
                $body['details'] = $typed;
            }
            $state = new SessionState(
                $requestId,
                json_encode($body, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_INVALID_UTF8_SUBSTITUTE | JSON_THROW_ON_ERROR),
                $state->checkoutId,
                $state->checkoutAddress,
                $state->checkoutLines,
            );
            $saveState($state);
        }

        $response = self::ask($key, $baseUrl, 'POST', self::CHECKOUTS_PATH, (string) $state->pendingPayload, $send);
        if ($response === null) {
            $saveState($state->answered());
            return new BuyResult(null, self::TRY_LATER, [], 401);
        }
        if (self::isUnanswered($response)) {
            return new BuyResult(null, self::NO_ANSWER, [], 503);
        }

        $decoded = json_decode($response->body, true);
        if ($response->status === 200) {
            $checkout = is_array($decoded) ? ($decoded['checkout'] ?? null) : null;
            $address = is_array($decoded) ? ($decoded['address'] ?? null) : null;
            if (is_string($checkout) && $checkout !== '' && is_string($address) && $address !== '') {
                $saveState(new SessionState(null, null, $checkout, $address, $wanted['lines']));
                return new BuyResult($address, '', [], 303);
            }
            return new BuyResult(null, self::NO_ANSWER, [], 503);
        }

        // Answered with a 4xx refusal: this request is over, and we keep nothing of it.
        $saveState($state->answered());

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
     * Whether the request without an answer asks for this too, so that it is sent again as it
     * was: a page loaded again brings no details, and those in it must not get lost.
     *
     * @param array<string, mixed> $wanted
     * @param array<string, string> $typed
     */
    private static function isPending(SessionState $state, array $wanted, array $typed): bool
    {
        $pending = json_decode($state->pendingPayload ?? '', true);
        if (!is_array($pending) || $state->pendingRequest === null) {
            return false;
        }
        $before = $pending['details'] ?? [];
        unset($pending['details'], $pending['request']);
        return $pending === $wanted && ($typed === [] || $typed === $before);
    }

    /**
     * @param array<string, string> $details
     * @return array<string, string> those that hold something, always in one order
     */
    private static function typed(array $details): array
    {
        $typed = [];
        foreach (self::DETAILS as $name) {
            $text = trim((string) ($details[$name] ?? ''));
            if ($text !== '') {
                $typed[$name] = $text;
            }
        }
        return $typed;
    }

    /**
     * @param callable(string, string, array<string, string>, string): HttpResponse $send
     * @return HttpResponse|null null without a key that can sign
     */
    private static function ask(
        string $key,
        string $baseUrl,
        string $method,
        string $path,
        string $body,
        callable $send,
    ): ?HttpResponse {
        $headers = Signing::headers($key, $method, $path, $body);
        if ($headers === null) {
            return null;
        }
        if ($method === 'POST') {
            $headers['Content-Type'] = 'application/json';
        }
        return $send($method, rtrim($baseUrl, '/') . $path, $headers, $body);
    }

    private static function isUnanswered(?HttpResponse $response): bool
    {
        return $response !== null
            && ($response->networkError || $response->status >= 500 || $response->status === 0);
    }

    /**
     * How a checkout stands, `over` for one we do not know; null when we did not say.
     */
    private static function standingIn(?HttpResponse $response): ?string
    {
        if ($response === null || $response->networkError) {
            return null;
        }
        if ($response->status === 404) {
            return 'over';
        }
        $decoded = $response->status === 200 ? json_decode($response->body, true) : null;
        $standing = is_array($decoded) ? ($decoded['state'] ?? null) : null;
        return in_array($standing, ['open', 'paying', 'paid', 'over'], true) ? $standing : null;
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
        $standing = self::standingIn(self::ask($key, $baseUrl, 'GET', $path, '', $send));
        if ($standing === 'paid' || $standing === 'over') {
            $saveState($state->withoutCheckout());
        }
        return $standing === 'paid'
            ? new CartStanding(true, 'Thank you: your order is paid.')
            : new CartStanding(false, '');
    }

    /**
     * Generates a random URL-safe request id matching ^[A-Za-z0-9_-]{8,64}$.
     */
    public static function randomRequestId(): string
    {
        return rtrim(strtr(base64_encode(random_bytes(18)), '+/', '-_'), '=');
    }
}
