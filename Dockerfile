ARG PHP_VERSION=8.4.28
# New Relic agent: CI (discover.py) picks a release at least 7 days old, takes its sha256 from New Relic's
# release-data on GitHub and checks the tarball's GPG signature. These defaults are the reviewed floor.
ARG NEW_RELIC_VERSION=12.13.0.43
ARG NEW_RELIC_SHA256=dca19d0a845b78dc9fc5e412c215d6534b0232428ab6e0eec05d9d82091e4f21

FROM php:${PHP_VERSION}-fpm

ARG NEW_RELIC_VERSION
ARG NEW_RELIC_SHA256

RUN apt update -y \
    && apt install -y \
        zlib1g-dev \
        libzip-dev \
        libicu-dev \
        libjpeg-dev \
        libjpeg62-turbo-dev \
        libonig-dev \
        libsodium-dev \
        libfreetype6-dev \
        libxml2-dev \
        libxslt1-dev \
        libpng-dev \
    && apt clean -y \
    && docker-php-ext-configure gd --with-jpeg --with-freetype \
    && docker-php-ext-install -j$(nproc) \
        bcmath \
        gd \
        intl \
        mbstring \
        sodium \
        pdo_mysql \
        soap \
        simplexml \
        sockets \
        xsl \
        zip \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL -o /tmp/newrelic.tar.gz https://download.newrelic.com/php_agent/archive/${NEW_RELIC_VERSION}/newrelic-php5-${NEW_RELIC_VERSION}-linux.tar.gz \
    && echo "${NEW_RELIC_SHA256}  /tmp/newrelic.tar.gz" | sha256sum -c - \
    && mkdir -p /usr/local/lib/php/extensions/newrelic \
    && tar zxf /tmp/newrelic.tar.gz -C /usr/local/lib/php/extensions/newrelic --strip-components 1 \
    && rm /tmp/newrelic.tar.gz \
    && cd /usr/local/lib/php/extensions/newrelic \
    && NR_INSTALL_SILENT=1 ./newrelic-install install
