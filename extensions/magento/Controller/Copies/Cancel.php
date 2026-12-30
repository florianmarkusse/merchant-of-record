<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Controller\Copies;

use BorderTabby\Extension\Model\Config;
use BorderTabby\Extension\Model\OrderCopyProcessor;
use BorderTabby\Protocol\CopyWire;
use Magento\Framework\App\Action\HttpPostActionInterface;
use Magento\Framework\App\CsrfAwareActionInterface;
use Magento\Framework\App\Request\Http as HttpRequest;
use Magento\Framework\App\Request\InvalidRequestException;
use Magento\Framework\App\RequestInterface;
use Magento\Framework\Controller\Result\Raw;
use Magento\Framework\Controller\ResultFactory;
use Magento\Framework\Controller\ResultInterface;

/**
 * POST /bordertabby/v1/orders/{id}/cancel
 */
final class Cancel implements HttpPostActionInterface, CsrfAwareActionInterface
{
    public function __construct(
        private readonly RequestInterface $request,
        private readonly ResultFactory $resultFactory,
        private readonly Config $config,
        private readonly OrderCopyProcessor $processor,
    ) {}

    public function execute(): ResultInterface
    {
        $givenKey = $this->request instanceof HttpRequest
            ? (string) $this->request->getHeader(CopyWire::WRITE_KEY_HEADER)
            : '';
        $rawBody = $this->request instanceof HttpRequest
            ? (string) $this->request->getContent()
            : '';
        $orderId = (int) $this->request->getParam('id');

        $outcome = $this->processor->cancel($this->config->writeKey(), $givenKey, $orderId, $rawBody);

        /** @var Raw $result */
        $result = $this->resultFactory->create(ResultFactory::TYPE_RAW);
        $result->setHttpResponseCode($outcome->status);
        if ($outcome->body !== null) {
            $result->setHeader('Content-Type', 'application/json', true);
            $result->setContents(json_encode($outcome->body, JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR));
        }
        return $result;
    }

    public function createCsrfValidationException(RequestInterface $request): ?InvalidRequestException
    {
        return null;
    }

    public function validateForCsrf(RequestInterface $request): ?bool
    {
        // Authenticated by BorderTabby-Write-Key header inside OrderCopyProcessor.
        return true;
    }
}
