<?php
declare(strict_types=1);

/** The countries of the "Buy from abroad" form, in a shop that itself ships to Singapore only. Required by run.php. */

namespace Magento\Framework\View\Element {
    class Template {}
}

namespace Magento\Directory\Model\ResourceModel\Country {
    final class Collection
    {
        /** @var list<string> */
        private array $codes = ['SG', 'MY'];

        public function loadByStore(): self
        {
            $this->codes = ['SG'];
            return $this;
        }

        /** @return list<array{value: string, label: string}> */
        public function toOptionArray(string|bool $emptyLabel): array
        {
            return array_map(static fn (string $code): array => ['value' => $code, 'label' => "Country {$code}"], $this->codes);
        }
    }

    final class CollectionFactory
    {
        public function create(): Collection
        {
            return new Collection();
        }
    }
}

namespace {
    require_once __DIR__ . '/../Block/Cart/BuyAbroad.php';

    $class = new ReflectionClass(BorderTabby\Extension\Block\Cart\BuyAbroad::class);
    $block = $class->newInstanceWithoutConstructor();
    $class->getProperty('countryCollectionFactory')->setValue(
        $block,
        new Magento\Directory\Model\ResourceModel\Country\CollectionFactory(),
    );
    check(
        array_column($block->getCountries(), 'code') === ['MY', 'SG'],
        'the form offers countries the shop itself does not ship to',
    );
}
