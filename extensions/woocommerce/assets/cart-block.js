(function () {
  if (!window.wp || !window.wc || !window.wc.blocksCheckout || !window.borderTabbyCart) {
    return;
  }
  const { registerPlugin } = window.wp.plugins;
  const { createElement, useState } = window.wp.element;
  const { ExperimentalOrderMeta } = window.wc.blocksCheckout;
  const cfg = window.borderTabbyCart;

  const BuyAbroadForm = function (props) {
    const cart = props && props.cart ? props.cart : null;
    if (cart && Array.isArray(cart.items) && cart.items.length === 0) {
      return null;
    }
    const countryEntries = Object.entries(cfg.countries || {});
    const initial = cfg.defaultCountry || (countryEntries.length > 0 ? countryEntries[0][0] : '');
    const [country, setCountry] = useState(initial);

    const options = countryEntries.map(function (entry) {
      return createElement('option', { key: entry[0], value: entry[0] }, entry[1]);
    });

    return createElement(
      'div',
      {
        className: 'bordertabby-buy-abroad',
        style: { marginTop: '1em', padding: '1em', border: '1px solid #ddd' },
      },
      createElement(
        'form',
        { method: 'post', action: cfg.cartUrl },
        createElement('input', { type: 'hidden', name: cfg.nonceField, value: cfg.nonce }),
        createElement('input', { type: 'hidden', name: cfg.submitField, value: '1' }),
        createElement(
          'p',
          null,
          createElement(
            'label',
            { htmlFor: 'bordertabby-block-country' },
            createElement('strong', null, 'Delivering abroad? Choose your country:')
          ),
          createElement(
            'select',
            {
              id: 'bordertabby-block-country',
              name: cfg.countryField,
              value: country,
              onChange: function (e) { setCountry(e.target.value); },
              style: { width: '100%', margin: '0.5em 0' },
            },
            options
          )
        ),
        createElement(
          'p',
          null,
          createElement(
            'button',
            {
              type: 'submit',
              className: 'wp-element-button components-button wc-block-components-button',
              style: { width: '100%' },
            },
            'Buy from abroad'
          )
        ),
        createElement(
          'p',
          { className: 'bordertabby-notice', style: { fontSize: '0.9em', marginBottom: 0 } },
          cfg.notice
        )
      )
    );
  };

  registerPlugin('bordertabby-cart-abroad', {
    render: function () {
      return createElement(ExperimentalOrderMeta, null, createElement(BuyAbroadForm, null));
    },
    scope: 'woocommerce-checkout',
  });
})();
