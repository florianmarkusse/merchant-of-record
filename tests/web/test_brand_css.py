"""A shop's own color on its storefront (docs/design-storefront.md §6): whatever it is,
each pair of colors keeps the contrast WCAG 2.1 AA asks for."""

import re

from mor.ids import BrandColor
from mor.web.brand_css import brand_css
from tests.web.test_accessibility import CSS, contrast, pairs_of, themes_of


def test_any_color_keeps_every_pair_of_the_stylesheet_readable() -> None:
    css = re.sub(
        r"/\*.*?\*/", "", (CSS / "storefront.css").read_text(), flags=re.DOTALL
    )
    plain = themes_of(css)
    assert len(plain) == 2
    levels = (*range(0, 256, 15),)
    for red in levels:
        for green in levels:
            for blue in levels:
                color = BrandColor(f"#{red:02x}{green:02x}{blue:02x}")
                own = themes_of(brand_css(color))
                assert len(own) == 2
                for before, after in zip(plain, own, strict=True):
                    colors = before | after
                    assert colors["accent"] == color
                    for pair in pairs_of("storefront.css"):
                        ratio = contrast(
                            colors[pair.foreground], colors[pair.background]
                        )
                        assert ratio >= pair.minimum, (color, pair)
