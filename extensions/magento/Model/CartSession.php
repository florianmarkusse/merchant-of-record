<?php
declare(strict_types=1);

namespace BorderTabby\Extension\Model;

use BorderTabby\Protocol\SessionState;
use Magento\Checkout\Model\Session as CheckoutSession;
use Magento\Quote\Api\CartRepositoryInterface;

/**
 * Bridges Magento's Checkout Session / Quote with BorderTabby's SessionState and cart lines.
 */
final class CartSession
{
    private const SESSION_KEY = 'bordertabby_checkout_state';

    public function __construct(
        private readonly CheckoutSession $checkoutSession,
        private readonly CartRepositoryInterface $cartRepository,
    ) {}

    public function loadState(): SessionState
    {
        $raw = $this->checkoutSession->getData(self::SESSION_KEY);
        if (!is_array($raw)) {
            return new SessionState();
        }
        return new SessionState(
            isset($raw['pending_request']) && is_string($raw['pending_request']) ? $raw['pending_request'] : null,
            isset($raw['pending_payload']) && is_string($raw['pending_payload']) ? $raw['pending_payload'] : null,
            isset($raw['checkout_id']) && is_string($raw['checkout_id']) ? $raw['checkout_id'] : null,
        );
    }

    public function saveState(SessionState $state): void
    {
        $this->checkoutSession->setData(self::SESSION_KEY, [
            'pending_request' => $state->pendingRequest,
            'pending_payload' => $state->pendingPayload,
            'checkout_id' => $state->checkoutId,
        ]);
    }

    /**
     * Extracts visible quote items as BorderTabby protocol lines.
     *
     * @return list<array{variant: string, quantity: int}>
     */
    public function cartLines(): array
    {
        $quote = $this->checkoutSession->getQuote();
        $items = [];
        foreach ($quote->getAllVisibleItems() as $item) {
            $productId = (int) $item->getProduct()->getId();
            $quantity = (int) round((float) $item->getQty());
            if ($productId <= 0 || $quantity <= 0) {
                continue;
            }
            $childProductId = null;
            if ((string) $item->getProductType() === 'configurable') {
                $children = $item->getChildren();
                if (is_array($children) && count($children) > 0) {
                    $childProductId = (int) $children[0]->getProduct()->getId();
                }
            }
            $items[] = [
                'product_id' => $productId,
                'child_product_id' => $childProductId,
                'quantity' => $quantity,
            ];
        }
        return VariantId::aggregateCartLines($items);
    }

    public function emptyCart(): void
    {
        $quote = $this->checkoutSession->getQuote();
        if ((int) $quote->getId() > 0) {
            $quote->removeAllItems();
            $quote->collectTotals();
            $this->cartRepository->save($quote);
        }
    }
}
