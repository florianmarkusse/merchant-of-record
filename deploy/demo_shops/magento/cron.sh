#!/usr/bin/env bash
# Magento's cron, once a minute, from the moment the shop is installed.
set -euo pipefail
shopt -s inherit_errexit
cd /var/www/magento
while true; do
    if [ -f app/etc/env.php ]; then
        php bin/magento cron:run --quiet || echo "cron:run failed" >&2
    fi
    sleep 60
done
