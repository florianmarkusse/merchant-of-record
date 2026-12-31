<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Block\Cart;

use BorderTabby\Extension\Model\CartSession;
use BorderTabby\Extension\Model\Config;
use BorderTabby\Protocol\Signing;
use Magento\Directory\Model\ResourceModel\Country\CollectionFactory as CountryCollectionFactory;
use Magento\Framework\View\Element\Template;
use Magento\Framework\View\Element\Template\Context;

/**
 * Renders the "Buy from abroad" form inside Magento's cart page (`checkout.cart.methods`).
 */
class BuyAbroad extends Template
{
    private const NOTICE_TEXT =
        'Prices on this shop are the shop\'s own. At BorderTabby\'s checkout you will see the final international price, '
        . 'including BorderTabby\'s fees, shipping, duties and taxes. Shop coupons and gift cards do not carry over.';

    public function __construct(
        Context $context,
        private readonly Config $config,
        private readonly CartSession $cartSession,
        private readonly CountryCollectionFactory $countryCollectionFactory,
        array $data = [],
    ) {
        parent::__construct($context, $data);
    }

    public function isVisible(): bool
    {
        if (Signing::parseKey($this->config->sellingKey()) === null) {
            return false;
        }
        return count($this->cartSession->cartLines()) > 0;
    }

    public function getActionUrl(): string
    {
        return $this->getUrl('bordertabby/cart/abroad');
    }

    public function getNoticeText(): string
    {
        return self::NOTICE_TEXT;
    }

    /**
     * Every country, not only those the shop itself ships to: BorderTabby's checkout
     * says whether it delivers there.
     *
     * @return list<array{code: string, name: string}>
     */
    public function getCountries(): array
    {
        $collection = $this->countryCollectionFactory->create();
        $options = $collection->toOptionArray(false);
        $countries = [];
        foreach ($options as $option) {
            $code = isset($option['value']) ? (string) $option['value'] : '';
            $name = isset($option['label']) ? (string) $option['label'] : '';
            if ($code !== '' && $name !== '') {
                $countries[] = ['code' => $code, 'name' => $name];
            }
        }
        usort($countries, static fn (array $a, array $b): int => strcmp($a['name'], $b['name']));
        return $countries;
    }
}
