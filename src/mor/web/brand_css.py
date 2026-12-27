"""A merchant's own color on its storefront, as a stylesheet after `storefront.css`
(docs/design-storefront.md §6). A color may be any, so what stands on it, beside it and
in it is chosen by contrast (WCAG 2.1 AA): the color itself never changes. Pure."""

from dataclasses import dataclass

from mor.ids import BrandColor


TEXT = 4.5  # WCAG 1.4.3
BOUNDARY = 3.0  # WCAG 1.4.11
WHITE = "#ffffff"
BLACK = "#000000"  # one of the two has at least 4.58 on any color


@dataclass(frozen=True, kw_only=True)
class _Theme:
    """Of `storefront.css`: what the color stands on, and what stands in for it."""

    backgrounds: tuple[str, ...]
    text: str
    edge: str


_LIGHT = _Theme(backgrounds=("#f6f7f9", "#ffffff"), text="#1c2026", edge="#7d8590")
_DARK = _Theme(backgrounds=("#14171c", "#1c2027"), text="#e6e8eb", edge="#727b87")


def _luminance(color: str) -> float:
    channels: list[float] = []
    for offset in (1, 3, 5):
        channel = int(color[offset : offset + 2], 16) / 255
        if channel <= 0.04045:
            channels.append(channel / 12.92)
        else:
            channels.append(((channel + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast(first: str, second: str) -> float:
    lighter = max(_luminance(first), _luminance(second))
    darker = min(_luminance(first), _luminance(second))
    return (lighter + 0.05) / (darker + 0.05)


def _stands_out(color: str, theme: _Theme, least: float) -> bool:
    for background in theme.backgrounds:
        if _contrast(color, background) < least:
            return False
    return True


def _root(brand_color: BrandColor, theme: _Theme) -> str:
    color = str(brand_color)
    on_color = WHITE if _contrast(WHITE, color) >= _contrast(BLACK, color) else BLACK
    link = color if _stands_out(color, theme, TEXT) else theme.text
    edge = color if _stands_out(color, theme, BOUNDARY) else theme.edge
    return (
        f":root {{ --accent: {color}; --on-accent: {on_color};"
        f" --link: {link}; --accent-edge: {edge}; }}"
    )


def brand_css(color: BrandColor) -> str:
    dark = _root(color, _DARK)
    return f"{_root(color, _LIGHT)}\n@media (prefers-color-scheme: dark) {{ {dark} }}\n"


def brand_css_path(color: BrandColor) -> str:
    return f"/brand/{color.removeprefix('#')}.css"
