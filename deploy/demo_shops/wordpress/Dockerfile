FROM wordpress:7.2.0-php8.4-fpm

ARG WOOCOMMERCE=11.4.2
ARG WP_CLI=2.12.0

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends unzip; \
    rm -rf /var/lib/apt/lists/*; \
    curl -fsSL -o /usr/local/bin/wp \
        "https://github.com/wp-cli/wp-cli/releases/download/v${WP_CLI}/wp-cli-${WP_CLI}.phar"; \
    chmod 755 /usr/local/bin/wp; \
    curl -fsSL -o /tmp/woocommerce.zip \
        "https://downloads.wordpress.org/plugin/woocommerce.${WOOCOMMERCE}.zip"; \
    mkdir -p /opt/demo; \
    unzip -q /tmp/woocommerce.zip -d /opt/demo; \
    rm /tmp/woocommerce.zip

# Our plugin as a merchant gets it: the shared PHP in lib/, no tests.
COPY bordertabby /opt/demo/bordertabby

COPY shared /opt/demo/shared
COPY setup.sh products.php /opt/demo/
