<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Controller\Cart;

use BorderTabby\Extension\Model\CartSession;
use BorderTabby\Extension\Model\Config;
use BorderTabby\Extension\Model\HttpTransport;
use BorderTabby\Protocol\CheckoutClient;
use BorderTabby\Protocol\Signing;
use Magento\Framework\App\Action\HttpPostActionInterface;
use Magento\Framework\App\RequestInterface;
use Magento\Framework\Controller\Result\Redirect;
use Magento\Framework\Controller\ResultFactory;
use Magento\Framework\Controller\ResultInterface;
use Magento\Framework\Message\ManagerInterface as MessageManagerInterface;
use Magento\Framework\UrlInterface;

/**
 * POST /bordertabby/cart/abroad
 * Starts or retries a BorderTabby international checkout for the current Magento cart.
 */
final class Abroad implements HttpPostActionInterface
{
    public function __construct(
        private readonly RequestInterface $request,
        private readonly ResultFactory $resultFactory,
        private readonly UrlInterface $urlBuilder,
        private readonly MessageManagerInterface $messageManager,
        private readonly Config $config,
        private readonly CartSession $cartSession,
        private readonly HttpTransport $httpTransport,
    ) {}

    public function execute(): ResultInterface
    {
        /** @var Redirect $redirect */
        $redirect = $this->resultFactory->create(ResultFactory::TYPE_REDIRECT);
        $cartUrl = $this->urlBuilder->getUrl('checkout/cart');

        $key = $this->config->sellingKey();
        if (Signing::parseKey($key) === null) {
            return $redirect->setUrl($cartUrl);
        }

        $lines = $this->cartSession->cartLines();
        if (count($lines) === 0) {
            return $redirect->setUrl($cartUrl);
        }

        $country = trim((string) $this->request->getParam('bordertabby_country', ''));
        $result = CheckoutClient::buyAbroad(
            $key,
            $this->config->baseUrl(),
            $lines,
            $country,
            $cartUrl,
            $this->cartSession->loadState(),
            [$this->httpTransport, 'send'],
            [$this->cartSession, 'saveState'],
            static fn (): string => CheckoutClient::randomRequestId(),
        );

        if ($result->redirectTo !== null) {
            return $redirect->setUrl($result->redirectTo);
        }

        if ($result->message !== '') {
            $this->messageManager->addErrorMessage($result->message);
        }
        foreach ($result->lineMessages as $lineMessage) {
            $this->messageManager->addErrorMessage($lineMessage);
        }
        return $redirect->setUrl($cartUrl);
    }
}
