<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Observer;

use BorderTabby\Extension\Model\CartSession;
use BorderTabby\Extension\Model\Config;
use BorderTabby\Extension\Model\HttpTransport;
use BorderTabby\Protocol\CheckoutClient;
use BorderTabby\Protocol\Signing;
use Magento\Framework\Event\Observer;
use Magento\Framework\Event\ObserverInterface;
use Magento\Framework\Message\ManagerInterface as MessageManagerInterface;

/**
 * Checks the standing of an open BorderTabby checkout when the buyer returns to /checkout/cart.
 * Empties the cart only when BorderTabby reports `paid`.
 */
final class CheckCartObserver implements ObserverInterface
{
    public function __construct(
        private readonly Config $config,
        private readonly CartSession $cartSession,
        private readonly HttpTransport $httpTransport,
        private readonly MessageManagerInterface $messageManager,
    ) {}

    public function execute(Observer $observer): void
    {
        $key = $this->config->sellingKey();
        if (Signing::parseKey($key) === null) {
            return;
        }
        $state = $this->cartSession->loadState();
        if ($state->checkoutId === null) {
            return;
        }

        $standing = CheckoutClient::checkCart(
            $key,
            $this->config->baseUrl(),
            $state,
            [$this->httpTransport, 'send'],
            [$this->cartSession, 'saveState'],
        );

        if ($standing->emptyCart) {
            $this->cartSession->emptyCart();
        }
        if ($standing->notice !== '') {
            $this->messageManager->addSuccessMessage($standing->notice);
        }
    }
}
