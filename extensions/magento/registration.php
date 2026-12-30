<?php
declare(strict_types=1);

use Magento\Framework\Component\ComponentRegistrar;

// Load the shared BorderTabby PHP protocol core (in-repo sibling or bundled lib/).
$protocolDir = is_dir(__DIR__ . '/../php') ? __DIR__ . '/../php' : __DIR__ . '/lib';
require_once $protocolDir . '/Signing.php';
require_once $protocolDir . '/CheckoutClient.php';
require_once $protocolDir . '/Money.php';
require_once $protocolDir . '/CopyWire.php';

ComponentRegistrar::register(
    ComponentRegistrar::MODULE,
    'BorderTabby_Extension',
    __DIR__,
);
