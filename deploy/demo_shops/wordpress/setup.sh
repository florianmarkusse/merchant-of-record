#!/usr/bin/env bash
# Installs the shop, or brings an installed one up to date. Safe to run again.
set -euo pipefail
shopt -s inherit_errexit
admin_password="$1"
cd /var/www/html

for plugin in woocommerce bordertabby; do
    rm -rf "wp-content/plugins/$plugin"
    cp -r "/opt/demo/$plugin" "wp-content/plugins/$plugin"
done

if ! wp core is-installed 2>/dev/null; then
    wp core install --url=https://woo.demo.bordertabby.com \
        --title="Pasar Threads" --admin_user=demo-admin \
        --admin_password="$admin_password" \
        --admin_email=demo-shops@bordertabby.com --skip-email
    # WordPress's own example post and page.
    wp post delete 1 2 --force
fi
wp plugin activate woocommerce bordertabby
wp core update-db
wp wc update

set_option() { wp option update "$1" "$2" --quiet; }
set_option blogdescription "A demo shop. Nothing here is really sold."
set_option blog_public 0
set_option users_can_register 0
set_option default_comment_status closed
set_option permalink_structure "/%postname%/"
set_option woocommerce_store_address "1 Demo Street"
set_option woocommerce_store_city Singapore
set_option woocommerce_store_postcode 018956
set_option woocommerce_default_country SG
set_option woocommerce_currency SGD
set_option woocommerce_weight_unit g
set_option woocommerce_calc_taxes no
set_option woocommerce_allowed_countries specific
wp option update woocommerce_specific_allowed_countries '["SG"]' --format=json --quiet
set_option woocommerce_coming_soon no
set_option woocommerce_allow_tracking no
set_option bordertabby_base_url https://sandbox.bordertabby.com
wp option update woocommerce_onboarding_profile '{"skipped":true}' --format=json --quiet
wp option update woocommerce_cod_settings \
    '{"enabled":"yes","title":"Cash on delivery"}' --format=json --quiet
wp wc tool run install_pages --user=demo-admin
wp rewrite flush

wp eval 'require "/opt/demo/products.php";'
shop_page=$(wp option get woocommerce_shop_page_id)
set_option page_on_front "$shop_page"
set_option show_on_front page
echo "WooCommerce shop is ready."
