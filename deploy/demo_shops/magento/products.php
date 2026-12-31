<?php
/** Puts the demo range into Magento. A product that is there is kept. */
declare(strict_types=1);

use Magento\Catalog\Api\Data\ProductInterface;
use Magento\Catalog\Api\ProductAttributeRepositoryInterface;
use Magento\Catalog\Api\ProductRepositoryInterface;
use Magento\Catalog\Model\Product;
use Magento\Catalog\Model\Product\Attribute\Source\Status;
use Magento\Catalog\Model\Product\Type;
use Magento\Catalog\Model\Product\Visibility;
use Magento\Catalog\Model\ProductFactory;
use Magento\Catalog\Setup\CategorySetupFactory;
use Magento\Catalog\Model\CategoryFactory;
use Magento\Catalog\Model\ResourceModel\Category\CollectionFactory as CategoryCollectionFactory;
use Magento\ConfigurableProduct\Helper\Product\Options\Factory as OptionsFactory;
use Magento\ConfigurableProduct\Model\Product\Type\Configurable;
use Magento\Framework\App\Bootstrap;
use Magento\Framework\App\Filesystem\DirectoryList;
use Magento\Framework\App\State;
use Magento\Framework\Exception\NoSuchEntityException;
use Magento\Framework\Setup\ModuleDataSetupInterface;

require '/var/www/magento/app/bootstrap.php';
require_once '/opt/demo/shared/garment.php';

$objects = Bootstrap::create(BP, $_SERVER)->getObjectManager();
$objects->get(State::class)->setAreaCode('adminhtml');
$products = $objects->get(ProductRepositoryInterface::class);
$attributes = $objects->get(ProductAttributeRepositoryInterface::class);

$range = json_decode((string) file_get_contents('/opt/demo/shared/products.json'), true, 16, JSON_THROW_ON_ERROR);

$options = ['colour' => [], 'size' => []];
foreach ($range as $item) {
    if (count($item['sizes']) > 0) {
        $options['colour'] = [...$options['colour'], ...array_column($item['colours'], 'name')];
        $options['size'] = [...$options['size'], ...$item['sizes']];
    }
}
$catalogSetup = $objects->get(CategorySetupFactory::class)
    ->create(['setup' => $objects->get(ModuleDataSetupInterface::class)]);
foreach (['colour' => 'Colour', 'size' => 'Size'] as $code => $label) {
    if ($catalogSetup->getAttributeId(Product::ENTITY, $code)) {
        continue;
    }
    $catalogSetup->addAttribute(Product::ENTITY, $code, [
        'type' => 'int',
        'input' => 'select',
        'label' => $label,
        'global' => 1,
        'required' => false,
        'user_defined' => true,
        'group' => 'General',
        'visible_on_front' => true,
        'used_in_product_listing' => true,
        'option' => ['values' => array_values(array_unique($options[$code]))],
    ]);
}
$objects->get(\Magento\Eav\Model\Config::class)->clear();

/** @return array<string, string> option id by its text */
function option_ids(ProductAttributeRepositoryInterface $attributes, string $code): array
{
    $ids = [];
    foreach ($attributes->get($code)->getSource()->getAllOptions(false) as $option) {
        $ids[(string) $option['label']] = (string) $option['value'];
    }
    return $ids;
}

function is_there(ProductRepositoryInterface $products, string $sku): bool
{
    try {
        $products->get($sku);
        return true;
    } catch (NoSuchEntityException) {
        return false;
    }
}

$categories = $objects->get(CategoryCollectionFactory::class)->create()->addFieldToFilter('name', 'Clothing');
$category = $categories->getFirstItem();
if (!$category->getId()) {
    $category = $objects->get(CategoryFactory::class)->create();
    $category->setName('Clothing')->setIsActive(true)->setParentId(2)->setPath('1/2')
        ->setStoreId(0)->save();
}

$media = $objects->get(\Magento\Framework\Filesystem::class)->getDirectoryWrite(DirectoryList::MEDIA);
$media->create('import');

$build = static function (array $item, string $sku, string $name, array $colour) use ($objects, $media, $category): Product {
    $picture = $media->getAbsolutePath('import/' . strtolower($sku) . '.png');
    draw_garment($picture, $item['kind'], $colour['hex']);
    $product = $objects->get(ProductFactory::class)->create();
    $product->setSku($sku)
        ->setName($name)
        ->setUrlKey(strtolower(str_replace(' ', '-', $name . '-' . $sku)))
        ->setAttributeSetId($product->getDefaultAttributeSetId())
        ->setWebsiteIds([1])
        ->setCategoryIds([$category->getId()])
        ->setStatus(Status::STATUS_ENABLED)
        ->setDescription($item['description'])
        ->setShortDescription($item['description'])
        ->setTaxClassId(0)
        ->setWeight($item['weight_g'] / 1000)
        ->setPrice(number_format($item['price_cents'] / 100, 2, '.', ''));
    $product->addImageToMediaGallery($picture, ['image', 'small_image', 'thumbnail'], false, false);
    return $product;
};

$colourIds = option_ids($attributes, 'colour');
$sizeIds = option_ids($attributes, 'size');
foreach ($range as $item) {
    if (is_there($products, $item['sku'])) {
        continue;
    }
    $counted = ['use_config_manage_stock' => 1, 'manage_stock' => 1, 'is_in_stock' => 1, 'qty' => $item['stock']];
    if (count($item['sizes']) === 0) {
        $simple = $build($item, $item['sku'], $item['name'], $item['colours'][0]);
        $simple->setTypeId(Type::TYPE_SIMPLE)
            ->setVisibility(Visibility::VISIBILITY_BOTH)
            ->setStockData($counted);
        $products->save($simple);
        continue;
    }
    $children = [];
    $used = ['colour' => [], 'size' => []];
    foreach ($item['colours'] as $colour) {
        $used['colour'][] = ['value_index' => $colourIds[$colour['name']]];
        foreach ($item['sizes'] as $size) {
            $sku = $item['sku'] . '-' . $colour['code'] . '-' . $size;
            if (!is_there($products, $sku)) {
                $child = $build($item, $sku, $item['name'] . ', ' . $colour['name'] . ', ' . $size, $colour);
                $child->setTypeId(Type::TYPE_SIMPLE)
                    ->setVisibility(Visibility::VISIBILITY_NOT_VISIBLE)
                    ->setStockData($counted)
                    ->setData('colour', $colourIds[$colour['name']])
                    ->setData('size', $sizeIds[$size]);
                $products->save($child);
            }
            $children[] = $products->get($sku)->getId();
        }
    }
    foreach ($item['sizes'] as $size) {
        $used['size'][] = ['value_index' => $sizeIds[$size]];
    }
    $axes = [];
    foreach (['colour', 'size'] as $position => $code) {
        $attribute = $attributes->get($code);
        $axes[] = [
            'attribute_id' => $attribute->getAttributeId(),
            'code' => $code,
            'label' => $attribute->getStoreLabel(),
            'position' => $position,
            'values' => $used[$code],
        ];
    }
    $parent = $build($item, $item['sku'], $item['name'], $item['colours'][0]);
    $parent->setTypeId(Configurable::TYPE_CODE)
        ->setVisibility(Visibility::VISIBILITY_BOTH)
        ->setStockData(['use_config_manage_stock' => 1, 'is_in_stock' => 1]);
    $extension = $parent->getExtensionAttributes();
    $extension->setConfigurableProductOptions($objects->get(OptionsFactory::class)->create($axes));
    $extension->setConfigurableProductLinks($children);
    $products->save($parent);
}
echo "Products are in.\n";
