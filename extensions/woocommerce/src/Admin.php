<?php
declare(strict_types=1);

namespace BorderTabby\WooCommerce;

use BorderTabby\Protocol\Signing;

/**
 * WordPress Admin settings page under WooCommerce -> BorderTabby.
 */
final class Admin
{
    public const OPTION_SELLING_KEY = 'bordertabby_selling_key';
    public const OPTION_BASE_URL = 'bordertabby_base_url';
    public const OPTION_ORDER_EMAIL = 'bordertabby_order_email';
    public const OPTION_WRITE_KEY = 'bordertabby_write_key';

    private const DEFAULT_BASE_URL = 'https://bordertabby.com';
    private const DEFAULT_ORDER_EMAIL = 'orders@bordertabby.com';
    private const NONCE_ACTION = 'bordertabby_save_settings';

    public static function register(): void
    {
        add_action('admin_menu', [self::class, 'addMenu']);
    }

    public static function baseUrl(): string
    {
        $url = trim((string) get_option(self::OPTION_BASE_URL, self::DEFAULT_BASE_URL));
        return $url !== '' ? rtrim($url, '/') : self::DEFAULT_BASE_URL;
    }

    public static function orderEmail(): string
    {
        $email = trim((string) get_option(self::OPTION_ORDER_EMAIL, self::DEFAULT_ORDER_EMAIL));
        return $email !== '' ? $email : self::DEFAULT_ORDER_EMAIL;
    }

    public static function addMenu(): void
    {
        add_submenu_page(
            'woocommerce',
            __('BorderTabby', 'bordertabby'),
            __('BorderTabby', 'bordertabby'),
            'manage_woocommerce',
            'bordertabby',
            [self::class, 'renderPage'],
        );
    }

    public static function renderPage(): void
    {
        if (!current_user_can('manage_woocommerce')) {
            return;
        }

        $shownWriteKey = null;
        $savedMessage = null;

        if (
            isset($_SERVER['REQUEST_METHOD'])
            && $_SERVER['REQUEST_METHOD'] === 'POST'
            && check_admin_referer(self::NONCE_ACTION)
        ) {
            if (isset($_POST['bordertabby_generate_write_key'])) {
                $newKey = rtrim(strtr(base64_encode(random_bytes(32)), '+/', '-_'), '=');
                update_option(self::OPTION_WRITE_KEY, $newKey, false);
                $shownWriteKey = $newKey;
            } else {
                $sellingKey = isset($_POST['selling_key']) ? trim(sanitize_text_field(wp_unslash((string) $_POST['selling_key']))) : '';
                $baseUrl = isset($_POST['base_url']) ? trim(esc_url_raw(wp_unslash((string) $_POST['base_url']))) : '';
                $orderEmail = isset($_POST['order_email']) ? trim(sanitize_email(wp_unslash((string) $_POST['order_email']))) : '';
                update_option(self::OPTION_SELLING_KEY, $sellingKey, false);
                update_option(self::OPTION_BASE_URL, $baseUrl !== '' ? $baseUrl : self::DEFAULT_BASE_URL, false);
                update_option(self::OPTION_ORDER_EMAIL, $orderEmail !== '' ? $orderEmail : self::DEFAULT_ORDER_EMAIL, false);
                $savedMessage = __('Settings saved.', 'bordertabby');
            }
        }

        $sellingKey = (string) get_option(self::OPTION_SELLING_KEY, '');
        $hasValidSellingKey = Signing::parseKey($sellingKey) !== null;
        $hasWriteKey = ((string) get_option(self::OPTION_WRITE_KEY, '')) !== '';
        $baseUrl = self::baseUrl();
        $orderEmail = self::orderEmail();

        echo '<div class="wrap">';
        echo '<h1>' . esc_html__('BorderTabby', 'bordertabby') . '</h1>';
        echo '<p>' . esc_html__('Manage your international orders, labels, refunds and settings in your ', 'bordertabby')
            . '<a href="' . esc_url($baseUrl . '/merchant') . '" target="_blank" rel="noopener">'
            . esc_html__('BorderTabby dashboard', 'bordertabby') . '</a>.</p>';

        if ($savedMessage !== null) {
            echo '<div class="notice notice-success"><p>' . esc_html($savedMessage) . '</p></div>';
        }
        if ($shownWriteKey !== null) {
            echo '<div class="notice notice-info"><p><strong>' . esc_html__('New order copies key (shown once):', 'bordertabby') . '</strong><br />';
            echo '<code>' . esc_html($shownWriteKey) . '</code><br />';
            echo esc_html__('Copy this key into BorderTabby under Orders in your shop.', 'bordertabby') . '</p></div>';
        }

        echo '<form method="post">';
        wp_nonce_field(self::NONCE_ACTION);
        echo '<table class="form-table">';
        echo '<tr><th><label for="selling_key">' . esc_html__('Selling key', 'bordertabby') . '</label></th><td>';
        echo '<input type="password" id="selling_key" name="selling_key" value="' . esc_attr($sellingKey) . '" class="regular-text" autocomplete="off" />';
        echo '<p class="description">' . esc_html(
            $hasValidSellingKey
                ? __('Active: buyers abroad can go from your cart to BorderTabby.', 'bordertabby')
                : __('Paste the key from BorderTabby under Sell in your shop.', 'bordertabby'),
        ) . '</p></td></tr>';

        echo '<tr><th><label for="base_url">' . esc_html__('BorderTabby URL', 'bordertabby') . '</label></th><td>';
        echo '<input type="url" id="base_url" name="base_url" value="' . esc_attr($baseUrl) . '" class="regular-text" /></td></tr>';

        echo '<tr><th><label for="order_email">' . esc_html__('BorderTabby order email', 'bordertabby') . '</label></th><td>';
        echo '<input type="email" id="order_email" name="order_email" value="' . esc_attr($orderEmail) . '" class="regular-text" />';
        echo '<p class="description">' . esc_html__('Used on copied orders so WooCommerce does not email the buyer directly.', 'bordertabby') . '</p></td></tr>';
        echo '</table>';
        submit_button(__('Save settings', 'bordertabby'));
        echo '</form>';

        echo '<hr /><h2>' . esc_html__('Order copies key', 'bordertabby') . '</h2>';
        echo '<p>' . esc_html(
            $hasWriteKey
                ? __('An order copies key is set. Generating a new one replaces the old key immediately.', 'bordertabby')
                : __('No order copies key is set yet. Generate one and paste it into BorderTabby under Orders in your shop.', 'bordertabby'),
        ) . '</p>';
        echo '<form method="post">';
        wp_nonce_field(self::NONCE_ACTION);
        echo '<input type="hidden" name="bordertabby_generate_write_key" value="1" />';
        submit_button(
            $hasWriteKey ? __('Generate new order copies key', 'bordertabby') : __('Generate order copies key', 'bordertabby'),
            'secondary',
        );
        echo '</form>';
        echo '</div>';
    }
}
