#!/usr/bin/env bash
# Installs the shop, or brings an installed one up to date. Safe to run again.
set -euo pipefail
shopt -s inherit_errexit
db_password="$1"
admin_password="$2"
admin_totp_secret="$3"
cd /var/www/magento

rm -rf app/code/BorderTabby/Extension
mkdir -p app/code/BorderTabby
cp -r /opt/demo/bordertabby app/code/BorderTabby/Extension

if [ ! -f app/etc/env.php ]; then
    php bin/magento setup:install --no-interaction \
        --base-url=https://magento.demo.bordertabby.com/ \
        --base-url-secure=https://magento.demo.bordertabby.com/ \
        --use-secure=1 --use-secure-admin=1 --use-rewrites=1 \
        --backend-frontname=admin \
        --db-host=magento-db --db-name=magento --db-user=magento \
        --db-password="$db_password" \
        --search-engine=opensearch --opensearch-host=opensearch --opensearch-port=9200 \
        --admin-firstname=Demo --admin-lastname=Admin --admin-user=demo-admin \
        --admin-email=demo-shops@bordertabby.com --admin-password="$admin_password" \
        --language=en_US --currency=SGD --timezone=Asia/Singapore
fi

php bin/magento module:enable BorderTabby_Extension
php bin/magento setup:upgrade --no-interaction

set_config() { php bin/magento config:set --quiet "$1" "$2"; }
set_config general/store_information/name "Pasar Threads"
set_config general/country/default SG
set_config general/country/allow SG
set_config general/locale/weight_unit kgs
set_config shipping/origin/country_id SG
set_config shipping/origin/postcode 018956
set_config shipping/origin/city Singapore
set_config shipping/origin/street_line1 "1 Demo Street"
set_config system/smtp/disable 1
# The admin's authenticator, given here as setting one up needs an email.
set_config twofactorauth/general/force_providers google
php bin/magento security:tfa:google:set-secret demo-admin "$admin_totp_secret"
set_config bordertabby/general/base_url https://sandbox.bordertabby.com

php /opt/demo/products.php
php bin/magento deploy:mode:set production
php bin/magento indexer:reindex
php bin/magento cache:flush
echo "Magento shop is ready."
