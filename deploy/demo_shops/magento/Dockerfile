FROM composer:2.11.4 AS composer

FROM php:8.4-fpm-trixie

ARG MAGE_OS=4.2.0

COPY --from=composer /usr/bin/composer /usr/local/bin/composer

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        git unzip libfreetype-dev libicu-dev libjpeg62-turbo-dev libpng-dev \
        libxml2-dev libxslt1-dev libzip-dev; \
    docker-php-ext-configure gd --with-freetype --with-jpeg; \
    docker-php-ext-install -j"$(nproc)" \
        bcmath ftp gd intl pcntl pdo_mysql soap sockets xsl zip; \
    docker-php-ext-enable opcache || true; \
    rm -rf /var/lib/apt/lists/*; \
    mkdir -p /var/www/magento; \
    chown www-data:www-data /var/www /var/www/magento

COPY php.ini /usr/local/etc/php/conf.d/magento.ini

USER www-data
RUN composer create-project --no-dev --no-interaction --no-progress \
        --repository-url=https://repo.mage-os.org/ \
        "mage-os/project-community-edition:${MAGE_OS}" /var/www/magento \
    && composer clear-cache
USER root

# Our module as a merchant gets it: the shared PHP in lib/, no tests.
COPY bordertabby /opt/demo/bordertabby

COPY shared /opt/demo/shared
COPY setup.sh cron.sh products.php /opt/demo/
WORKDIR /var/www/magento
