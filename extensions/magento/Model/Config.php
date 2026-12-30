<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Model;

use Magento\Framework\App\Config\ScopeConfigInterface;
use Magento\Store\Model\ScopeInterface;

/**
 * Reads BorderTabby settings from Magento store/website configuration.
 */
final class Config
{
    private const XML_SELLING_KEY = 'bordertabby/general/selling_key';
    private const XML_WRITE_KEY = 'bordertabby/general/write_key';
    private const XML_BASE_URL = 'bordertabby/general/base_url';
    private const XML_ORDER_EMAIL = 'bordertabby/general/order_email';

    private const DEFAULT_BASE_URL = 'https://bordertabby.com';
    private const DEFAULT_ORDER_EMAIL = 'orders@bordertabby.com';

    public function __construct(
        private readonly ScopeConfigInterface $scopeConfig,
    ) {}

    public function sellingKey(?int $websiteId = null): string
    {
        return trim((string) $this->scopeConfig->getValue(
            self::XML_SELLING_KEY,
            ScopeInterface::SCOPE_WEBSITE,
            $websiteId,
        ));
    }

    public function writeKey(?int $websiteId = null): string
    {
        return trim((string) $this->scopeConfig->getValue(
            self::XML_WRITE_KEY,
            ScopeInterface::SCOPE_WEBSITE,
            $websiteId,
        ));
    }

    public function baseUrl(?int $websiteId = null): string
    {
        $url = trim((string) $this->scopeConfig->getValue(
            self::XML_BASE_URL,
            ScopeInterface::SCOPE_WEBSITE,
            $websiteId,
        ));
        return $url !== '' ? rtrim($url, '/') : self::DEFAULT_BASE_URL;
    }

    public function orderEmail(?int $websiteId = null): string
    {
        $email = trim((string) $this->scopeConfig->getValue(
            self::XML_ORDER_EMAIL,
            ScopeInterface::SCOPE_WEBSITE,
            $websiteId,
        ));
        return $email !== '' ? $email : self::DEFAULT_ORDER_EMAIL;
    }
}
