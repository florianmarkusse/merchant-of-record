<?php
declare(strict_types=1);

namespace BorderTabby\WooCommerce;

use BorderTabby\Protocol\CheckoutClient;
use BorderTabby\Protocol\HttpResponse;
use BorderTabby\Protocol\SessionState;
use BorderTabby\Protocol\Signing;

/**
 * Buyer cart integration for both WooCommerce Classic Cart and Cart Block
 * (docs/design-in-shop.md §2).
 */
final class Cart
{
    private const SESSION_KEY = 'bordertabby_checkout_state';
    private const NONCE_ACTION = 'bordertabby_buy_abroad';
    private const NONCE_FIELD = 'bordertabby_nonce';
    private const SUBMIT_FIELD = 'bordertabby_buy_abroad';
    private const COUNTRY_FIELD = 'bordertabby_country';
    private const NOTICE_TEXT =
        'Prices on this shop are the shop\'s own. At BorderTabby\'s checkout you will see the final international price, '
        . 'including BorderTabby\'s fees, shipping, duties and taxes. Shop coupons and gift cards do not carry over.';

    public static function register(): void
    {
        add_action('template_redirect', [self::class, 'handleRequest'], 5);
        add_action('woocommerce_proceed_to_checkout', [self::class, 'renderClassicForm'], 25);
        add_action('enqueue_block_assets', [self::class, 'enqueueBlockScript']);
    }

    public static function handleRequest(): void
    {
        if (!function_exists('is_cart') || !is_cart()) {
            return;
        }
        $key = (string) get_option(Admin::OPTION_SELLING_KEY, '');
        if (Signing::parseKey($key) === null) {
            return;
        }

        if (
            isset($_SERVER['REQUEST_METHOD'])
            && $_SERVER['REQUEST_METHOD'] === 'POST'
            && isset($_POST[self::SUBMIT_FIELD])
        ) {
            self::handleBuyAbroad($key);
            return;
        }

        self::checkReturningBuyer($key);
    }

    public static function renderClassicForm(): void
    {
        $key = (string) get_option(Admin::OPTION_SELLING_KEY, '');
        if (Signing::parseKey($key) === null) {
            return;
        }
        if (!WC()->cart || WC()->cart->is_empty()) {
            return;
        }
        $defaultCountry = WC()->customer ? (string) WC()->customer->get_shipping_country() : '';
        $cartUrl = wc_get_cart_url();

        echo '<div class="bordertabby-buy-abroad" style="margin-top: 1em; padding: 1em; border: 1px solid #ddd;">';
        echo '<form method="post" action="' . esc_url($cartUrl) . '">';
        wp_nonce_field(self::NONCE_ACTION, self::NONCE_FIELD);
        echo '<input type="hidden" name="' . esc_attr(self::SUBMIT_FIELD) . '" value="1" />';
        echo '<p><label for="bordertabby-country"><strong>' . esc_html__('Delivering abroad? Choose your country:', 'bordertabby') . '</strong></label><br />';
        echo '<select id="bordertabby-country" name="' . esc_attr(self::COUNTRY_FIELD) . '" style="width: 100%; margin: 0.5em 0;">';
        foreach (self::countries() as $code => $name) {
            $selected = selected($defaultCountry, $code, false);
            echo '<option value="' . esc_attr((string) $code) . '"' . $selected . '>' . esc_html($name) . '</option>';
        }
        echo '</select></p>';
        echo '<p><button type="submit" class="button alt" style="width: 100%;">' . esc_html__('Buy from abroad', 'bordertabby') . '</button></p>';
        echo '<p class="bordertabby-notice" style="font-size: 0.9em; margin-bottom: 0;">' . esc_html(self::NOTICE_TEXT) . '</p>';
        echo '</form>';
        echo '</div>';
    }

    public static function enqueueBlockScript(): void
    {
        if (!function_exists('is_cart') || !is_cart()) {
            return;
        }
        $key = (string) get_option(Admin::OPTION_SELLING_KEY, '');
        if (Signing::parseKey($key) === null) {
            return;
        }
        wp_enqueue_script(
            'bordertabby-cart-block',
            plugins_url('assets/cart-block.js', dirname(__DIR__) . '/bordertabby.php'),
            ['wp-plugins', 'wp-element', 'wc-blocks-checkout'],
            '0.1.0',
            true,
        );
        $defaultCountry = WC()->customer ? (string) WC()->customer->get_shipping_country() : '';
        wp_localize_script('bordertabby-cart-block', 'borderTabbyCart', [
            'cartUrl' => wc_get_cart_url(),
            'nonce' => wp_create_nonce(self::NONCE_ACTION),
            'nonceField' => self::NONCE_FIELD,
            'submitField' => self::SUBMIT_FIELD,
            'countryField' => self::COUNTRY_FIELD,
            'countries' => self::countries(),
            'defaultCountry' => $defaultCountry,
            'notice' => self::NOTICE_TEXT,
        ]);
    }

    /**
     * WooCommerce's country names contain HTML entities (e.g. Cura&ccedil;ao);
     * decode them so both classic esc_html() and Cart Block React render them cleanly.
     *
     * @return array<string, string>
     */
    private static function countries(): array
    {
        $raw = WC()->countries ? WC()->countries->get_countries() : [];
        $decoded = [];
        foreach ($raw as $code => $name) {
            $decoded[(string) $code] = html_entity_decode((string) $name, ENT_QUOTES | ENT_HTML5, 'UTF-8');
        }
        return $decoded;
    }

    private static function handleBuyAbroad(string $key): void
    {
        $nonce = isset($_POST[self::NONCE_FIELD]) ? sanitize_text_field(wp_unslash((string) $_POST[self::NONCE_FIELD])) : '';
        if (!wp_verify_nonce($nonce, self::NONCE_ACTION)) {
            wc_add_notice(CheckoutClient::TRY_LATER, 'error');
            wp_safe_redirect(wc_get_cart_url(), 303);
            exit;
        }

        $country = isset($_POST[self::COUNTRY_FIELD]) ? sanitize_text_field(wp_unslash((string) $_POST[self::COUNTRY_FIELD])) : '';
        $lines = self::cartLines();
        if (count($lines) === 0) {
            wp_safe_redirect(wc_get_cart_url(), 303);
            exit;
        }

        $baseUrl = Admin::baseUrl();
        $result = CheckoutClient::buyAbroad(
            $key,
            $baseUrl,
            $lines,
            $country,
            wc_get_cart_url(),
            self::loadState(),
            [self::class, 'sendHttp'],
            [self::class, 'saveState'],
            static fn (): string => CheckoutClient::randomRequestId(),
        );

        if ($result->redirectTo !== null) {
            // Intentional external redirect to BorderTabby's checkout host.
            wp_redirect($result->redirectTo, 303);
            exit;
        }

        if ($result->message !== '') {
            wc_add_notice($result->message, 'error');
        }
        foreach ($result->lineMessages as $lineMessage) {
            wc_add_notice($lineMessage, 'error');
        }
        wp_safe_redirect(wc_get_cart_url(), 303);
        exit;
    }

    private static function checkReturningBuyer(string $key): void
    {
        $state = self::loadState();
        if ($state->checkoutId === null) {
            return;
        }
        $standing = CheckoutClient::checkCart(
            $key,
            Admin::baseUrl(),
            $state,
            [self::class, 'sendHttp'],
            [self::class, 'saveState'],
        );
        if ($standing->emptyCart && WC()->cart) {
            WC()->cart->empty_cart();
        }
        if ($standing->notice !== '') {
            wc_add_notice($standing->notice, 'success');
        }
    }

    /**
     * @return list<array{variant: string, quantity: int}>
     */
    private static function cartLines(): array
    {
        if (!WC()->cart) {
            return [];
        }
        /** @var array<string, int> $byVariant */
        $byVariant = [];
        foreach (WC()->cart->get_cart() as $item) {
            $productId = (int) ($item['product_id'] ?? 0);
            $variationId = (int) ($item['variation_id'] ?? 0);
            $quantity = (int) ($item['quantity'] ?? 0);
            if ($productId <= 0 || $quantity <= 0) {
                continue;
            }
            $variantId = self::encodeCartItem($productId, $variationId, (array) ($item['variation'] ?? []));
            $byVariant[$variantId] = ($byVariant[$variantId] ?? 0) + $quantity;
        }
        $lines = [];
        foreach ($byVariant as $variant => $qty) {
            $lines[] = ['variant' => $variant, 'quantity' => $qty];
        }
        return $lines;
    }

    /**
     * @param array<string, string> $cartVariation
     */
    private static function encodeCartItem(int $productId, int $variationId, array $cartVariation): string
    {
        if ($variationId <= 0) {
            return (string) $productId;
        }
        $parent = wc_get_product($productId);
        $variation = wc_get_product($variationId);
        if (!$parent || !$variation) {
            return (string) $variationId;
        }

        $axes = [];
        foreach ($parent->get_attributes() as $attribute) {
            if (!$attribute->get_variation()) {
                continue;
            }
            $slug = sanitize_title($attribute->get_name());
            $name = $attribute->is_taxonomy()
                ? wc_attribute_label($attribute->get_name(), $parent)
                : $attribute->get_name();
            $axes[] = ['slug' => $slug, 'name' => (string) $name, 'taxonomy' => $attribute->is_taxonomy() ? $attribute->get_name() : null];
        }

        $variationFixed = [];
        foreach ($variation->get_attributes() as $attrKey => $attrVal) {
            $variationFixed[sanitize_title((string) $attrKey)] = (string) $attrVal;
        }

        $selected = [];
        foreach ($axes as $axis) {
            $rawKey = 'attribute_' . $axis['slug'];
            $chosen = isset($cartVariation[$rawKey]) ? (string) $cartVariation[$rawKey] : '';
            if ($chosen === '' && $axis['taxonomy'] !== null) {
                $altKey = 'attribute_' . $axis['taxonomy'];
                $chosen = isset($cartVariation[$altKey]) ? (string) $cartVariation[$altKey] : '';
            }
            if ($chosen !== '' && $axis['taxonomy'] !== null) {
                $term = get_term_by('slug', $chosen, $axis['taxonomy']);
                if ($term && !is_wp_error($term)) {
                    $chosen = $term->name;
                }
            }
            $selected[$axis['slug']] = $chosen;
        }

        $pureAxes = array_map(
            static fn (array $a): array => ['slug' => $a['slug'], 'name' => $a['name']],
            $axes,
        );
        return VariantId::encode($productId, $variationId, $pureAxes, $variationFixed, $selected);
    }

    private static function loadState(): SessionState
    {
        if (!WC()->session) {
            return new SessionState();
        }
        $raw = WC()->session->get(self::SESSION_KEY);
        if (!is_array($raw)) {
            return new SessionState();
        }
        return new SessionState(
            isset($raw['pending_request']) && is_string($raw['pending_request']) ? $raw['pending_request'] : null,
            isset($raw['pending_payload']) && is_string($raw['pending_payload']) ? $raw['pending_payload'] : null,
            isset($raw['checkout_id']) && is_string($raw['checkout_id']) ? $raw['checkout_id'] : null,
        );
    }

    public static function saveState(SessionState $state): void
    {
        if (!WC()->session) {
            return;
        }
        WC()->session->set(self::SESSION_KEY, [
            'pending_request' => $state->pendingRequest,
            'pending_payload' => $state->pendingPayload,
            'checkout_id' => $state->checkoutId,
        ]);
    }

    /**
     * @param array<string, string> $headers
     */
    public static function sendHttp(string $method, string $url, array $headers, string $body): HttpResponse
    {
        $args = [
            'method' => $method,
            'headers' => $headers,
            'timeout' => 15,
            'redirection' => 0,
        ];
        if ($method !== 'GET') {
            $args['body'] = $body;
        }
        $response = wp_remote_request($url, $args);
        if (is_wp_error($response)) {
            return new HttpResponse(0, '', true);
        }
        $status = (int) wp_remote_retrieve_response_code($response);
        $rawBody = (string) wp_remote_retrieve_body($response);
        return new HttpResponse($status, $rawBody, false);
    }
}
