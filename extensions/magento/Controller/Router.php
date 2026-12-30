<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Controller;

use Magento\Framework\App\ActionFactory;
use Magento\Framework\App\ActionInterface;
use Magento\Framework\App\Request\Http as HttpRequest;
use Magento\Framework\App\RequestInterface;
use Magento\Framework\App\RouterInterface;

/**
 * Custom frontend router matching BorderTabby's order-copy wire paths:
 * - POST /bordertabby/v1/orders            -> Controller\Copies\Create
 * - POST /bordertabby/v1/orders/{id}/cancel -> Controller\Copies\Cancel
 */
final class Router implements RouterInterface
{
    public function __construct(
        private readonly ActionFactory $actionFactory,
    ) {}

    public function match(RequestInterface $request): ?ActionInterface
    {
        if (!$request instanceof HttpRequest) {
            return null;
        }
        $path = trim($request->getPathInfo(), '/');
        if ($path === 'bordertabby/v1/orders') {
            $request->setModuleName('bordertabby')
                ->setControllerName('copies')
                ->setActionName('create');
            return $this->actionFactory->create(Copies\Create::class);
        }
        if (preg_match('#^bordertabby/v1/orders/([1-9][0-9]*)/cancel$#', $path, $matches) === 1) {
            $request->setModuleName('bordertabby')
                ->setControllerName('copies')
                ->setActionName('cancel')
                ->setParam('id', $matches[1]);
            return $this->actionFactory->create(Copies\Cancel::class);
        }
        return null;
    }
}
