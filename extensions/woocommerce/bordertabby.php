<?php
/**
 * Plugin Name: BorderTabby
 * Description: Sell internationally from your WooCommerce cart and receive BorderTabby order copies.
 * Version: 0.1.0
 * Requires PHP: 8.1
 * Requires Plugins: woocommerce
 * License: Proprietary
 */
declare(strict_types=1);

if (!defined('ABSPATH')) {
    exit;
}

(static function (): void {
    // Load the shared BorderTabby PHP protocol core (in-repo sibling or bundled lib/).
    $protocolDir = is_dir(__DIR__ . '/../php') ? __DIR__ . '/../php' : __DIR__ . '/lib';
    require_once $protocolDir . '/Signing.php';
    require_once $protocolDir . '/CheckoutClient.php';
    require_once $protocolDir . '/Money.php';
    require_once $protocolDir . '/CopyWire.php';

    require_once __DIR__ . '/src/VariantId.php';
    require_once __DIR__ . '/src/Admin.php';
    require_once __DIR__ . '/src/Cart.php';
    require_once __DIR__ . '/src/OrderCopies.php';

    register_activation_hook(__FILE__, [BorderTabby\WooCommerce\OrderCopies::class, 'ensureTable']);

    add_action('plugins_loaded', static function (): void {
        if (!class_exists('WooCommerce')) {
            return;
        }
        BorderTabby\WooCommerce\Admin::register();
        BorderTabby\WooCommerce\Cart::register();
        BorderTabby\WooCommerce\OrderCopies::register();
    });
})();
