"""What a machine can check of WCAG 2.1 AA (the conventions' `web.md`,
Accessibility): on every page of ours one `h1`, headings that skip no level,
ids used once, and a name on every control; in every stylesheet the contrast
of each pair of colors it uses, light and dark. That a name says something
useful is for a person to judge. The fake vendors' own pages are left out:
they stand for pages that are not ours."""

import ast
import asyncio
import pathlib
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import override

from tests.helpers import empty_tables
from tests.payments.support import Setup, with_setup
from tests.web.page_states import (
    WIRING,
    PageState,
    copied_order_pages,
    own_address_pages,
    page_states,
    shop_selling_pages,
    storefront_pages,
)


REPO = pathlib.Path(__file__).resolve().parents[2]
CSS = REPO / "static" / "css"

# What the route table answers with something other than a page.
NOT_PAGES = frozenset(
    {
        "/extension/v1/countries",
        "/extension/v1/checkouts/{session_id}",
        "/v1/checkout_sessions/{session_id}",
        "/v1/orders/{order_id}",
        "/v1/orders/{order_id}/label",
        "/v1/refunds/{refund_id}",
        "/v1/returns",
        "/v1/returns/{return_id}",
        "/v1/balance",
        "/v1/payouts",
        "/v1/disputes",
        "/v1/disputes/{dispute_id}",
        "/v1/merchant",
        "/v1/merchant/returns",
        "/c/{session_id}/events",
        "/o/{token}/events",
        "/o/{token}/returns/{number}/label.pdf",
        "/o/{token}/invoice.pdf",
        "/o/{token}/credit-notes/{number}.pdf",
        "/brand/{color}.css",
        "/healthz",
        "/.well-known/merchant-address",
        "/shops/{app_id}/orders/{order_id}/label",
        "/merchant/{place}/orders/{order_id}/label",
    }
)


# --- the structure of a page ----------------------------------------------


@dataclass(kw_only=True)
class _Element:
    tag: str
    attributes: dict[str, str | None]
    texts: list[str] = field(default_factory=list[str])
    labelled: bool = False  # it is the first control inside a <label>


VOID = frozenset({"br", "hr", "img", "input", "link", "meta"})
FIELDS = frozenset({"input", "select", "textarea"})
# The text inside these is not the text of the label around them.
OWN_TEXT = frozenset({"select", "textarea", "button"})


class _Reader(HTMLParser):
    """Every element of a page in document order, each with the text inside
    it. The standard library's parser is used by subclassing it."""

    def __init__(self) -> None:
        super().__init__()
        self.elements: list[_Element] = []
        self.open: list[_Element] = []
        self.labels: dict[int, list[_Element]] = {}  # by id() of the label

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        element = _Element(tag=tag, attributes=dict(attrs))
        self.elements.append(element)
        if tag == "img":  # it reads as its `alt`, for the link around it too
            self.handle_data(element.attributes.get("alt") or "")
        if tag in FIELDS and element.attributes.get("type") != "hidden":
            for outer in self.open:
                if outer.tag == "label":
                    self.labels.setdefault(id(outer), []).append(element)
        if tag not in VOID:
            self.open.append(element)

    @override
    def handle_data(self, data: str) -> None:
        own_text = False
        for element in reversed(self.open):
            if element.tag != "label" or not own_text:
                element.texts.append(data)
            if element.tag in OWN_TEXT:
                own_text = True

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag in VOID:
            return
        assert self.open and self.open[-1].tag == tag, f"</{tag}> closes nothing"
        closed = self.open.pop()
        if tag == "label" and "".join(closed.texts).strip():
            # A label names the first control inside it, and no other.
            for control in self.labels.get(id(closed), [])[:1]:
                control.labelled = True


def _elements(page: str) -> list[_Element]:
    reader = _Reader()
    reader.feed(page)
    reader.close()
    assert reader.open == [], "an element is never closed"
    return reader.elements


def _has_name(element: _Element, label_targets: set[str]) -> bool:
    if (element.attributes.get("aria-label") or "").strip():
        return True
    if element.tag in FIELDS:
        return element.labelled or element.attributes.get("id") in label_targets
    return "".join(element.texts).strip() != ""


def structure_faults(page: str) -> list[str]:
    elements = _elements(page)
    faults: list[str] = []
    levels: list[int] = []
    ids: list[str] = []
    label_targets: set[str] = set()
    for element in elements:
        if re.fullmatch("h[1-6]", element.tag):
            levels.append(int(element.tag[1]))
        element_id = element.attributes.get("id")
        if element_id is not None:
            ids.append(element_id)
        target = element.attributes.get("for")
        if element.tag == "label" and target is not None:
            label_targets.add(target)
        if element.tag == "html" and not element.attributes.get("lang"):
            faults.append("no lang on <html>")
        if element.tag == "img" and "alt" not in element.attributes:
            faults.append("an <img> without alt")
    if levels.count(1) != 1:
        faults.append(f"{levels.count(1)} h1, not one")
    before = 0
    for level in levels:
        if level > before + 1:
            faults.append(f"h{level} follows h{before}")
        before = level
    for element_id in sorted(set(ids)):
        if ids.count(element_id) > 1:
            faults.append(f"id {element_id!r} used {ids.count(element_id)} times")
    for element in elements:
        for attribute in ("aria-describedby", "aria-labelledby", "for"):
            for named in (element.attributes.get(attribute) or "").split():
                if named not in ids:
                    faults.append(f"{attribute}={named!r} names no element")
        is_control = (
            element.tag in FIELDS and element.attributes.get("type") != "hidden"
        )
        is_link = element.tag == "a" and "href" in element.attributes
        is_picture = element.attributes.get("role") == "img"
        if is_control or is_link or is_picture or element.tag in ("button", "summary"):
            if not _has_name(element, label_targets):
                faults.append(f"<{element.tag} {element.attributes}> has no name")
    return faults


def _paths_in(tree: ast.AST) -> set[str]:
    """Of each `_get`: the helper itself has a name for its path."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "_get":
                found.add(str(ast.literal_eval(node.args[0])))
    return found


def _page_routes() -> set[str]:
    """The GET routes of the route table that answer with a page. A merchant's pages
    count at both of the addresses they are mounted at, as each is framed otherwise; a
    storefront's once."""
    tree = ast.parse((REPO / "src" / "mor" / "web" / "main.py").read_text())
    found: set[str] = set()
    mounted: set[str] = set()
    for statement in ast.walk(tree):
        if not isinstance(statement, ast.AnnAssign | ast.Assign | ast.Expr):
            continue
        if isinstance(statement, ast.AnnAssign) and (
            ast.unparse(statement.target) == "merchant_pages"
        ):
            mounted = _paths_in(statement)
        else:
            found |= _paths_in(statement)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node).endswith(
            "routes=merchant_pages)"
        ):
            prefix = str(ast.literal_eval(node.args[0]))
            for path in mounted:
                found.add(prefix + path)
    assert NOT_PAGES <= found, "NOT_PAGES names a route that is gone"
    return found - NOT_PAGES


def test_every_page_has_one_h1_ordered_headings_unique_ids_and_named_controls(
    database_url: str,
) -> None:
    faults: list[str] = []
    opened: set[str] = set()

    def read(pages: list[PageState]) -> None:
        for page in pages:
            opened.add(page.route)
            for fault in structure_faults(page.html):
                faults.append(f"{page.route} ({page.state}): {fault}")

    async def body(setup: Setup) -> None:
        read(await page_states(setup))

    async def at_storefront() -> None:
        await empty_tables(database_url)
        read(await storefront_pages(database_url))
        await empty_tables(database_url)
        read(await copied_order_pages(database_url))
        await empty_tables(database_url)
        read(await own_address_pages(database_url))
        await empty_tables(database_url)
        read(await shop_selling_pages(database_url))

    asyncio.run(with_setup(database_url, WIRING, body))
    asyncio.run(at_storefront())
    assert faults == []
    # A new page joins tests/web/page_states.py, or NOT_PAGES if it is none.
    assert opened == _page_routes()


def _page(content: str) -> str:
    return f'<html lang="en"><body><h1>Title</h1>{content}</body></html>'


def test_the_structure_check_finds_each_fault() -> None:
    assert structure_faults(_page('<label>Name <input type="text" /></label>')) == []
    assert structure_faults(_page('<input type="hidden" />')) == []
    logo = '<a href="/x"><img src="x.png" alt="Linen" /></a>'
    assert structure_faults(_page(logo)) == []
    for content, fault in (
        ("<h1>Another</h1>", "2 h1, not one"),
        ("<h3>Deep</h3>", "h3 follows h1"),
        ('<p id="a"></p><p id="a"></p>', "id 'a' used 2 times"),
        ('<p aria-describedby="b"></p>', "aria-describedby='b' names no element"),
        ('<input type="text" />', "has no name"),
        # The words of its own options do not name a select.
        ("<label><select><option>One</option></select></label>", "has no name"),
        # A label names its first control only.
        ("<label>Size <input /><input /></label>", "has no name"),
        ('<a href="/x"></a>', "has no name"),
        ('<a href="/x"><img src="x.png" alt="" /></a>', "has no name"),
        ('<button type="submit"> </button>', "has no name"),
        ('<svg role="img"></svg>', "has no name"),
        ('<img src="x.png" />', "an <img> without alt"),
    ):
        (found,) = structure_faults(_page(content))
        assert fault in found, content


# --- the contrast of the colors -------------------------------------------


TEXT = 4.5  # WCAG 1.4.3
BOUNDARY = 3.0  # WCAG 1.4.11: a control's edge, a colored key


@dataclass(frozen=True, kw_only=True)
class Pair:
    """A color on a background, both custom properties of the stylesheet."""

    foreground: str
    background: str
    minimum: float


def _pairs(minimum: float, foreground: str, *backgrounds: str) -> list[Pair]:
    pairs: list[Pair] = []
    for background in backgrounds:
        pairs.append(
            Pair(foreground=foreground, background=background, minimum=minimum)
        )
    return pairs


def pairs_of(stylesheet: str) -> list[Pair]:
    match stylesheet:
        case "buyer.css":
            return [
                *_pairs(TEXT, "text", "bg", "surface", "bad-soft"),
                *_pairs(TEXT, "muted", "bg", "surface"),
                *_pairs(TEXT, "accent", "bg", "surface"),
                *_pairs(TEXT, "bad", "surface"),
                *_pairs(TEXT, "on-accent", "accent"),
                *_pairs(BOUNDARY, "edge", "surface"),
                *_pairs(BOUNDARY, "bad", "surface"),
                *_pairs(BOUNDARY, "accent", "surface"),
            ]
        case "invoice.css":
            return [*_pairs(TEXT, "ink", "bg"), *_pairs(TEXT, "muted", "bg")]
        case "shop.css":
            return [
                *_pairs(TEXT, "text", "bg", "surface", "accent-soft"),
                *_pairs(TEXT, "text", "warn-soft", "bad-soft"),
                *_pairs(TEXT, "muted", "bg", "surface"),
                *_pairs(TEXT, "accent", "bg", "surface", "accent-soft", "warn-soft"),
                *_pairs(TEXT, "on-accent", "accent"),
                *_pairs(BOUNDARY, "edge", "bg", "surface", "warn-soft"),
                *_pairs(BOUNDARY, "accent", "bg", "surface", "accent-soft"),
                *_pairs(BOUNDARY, "accent", "warn-soft"),
                *_pairs(BOUNDARY, "warn", "warn-soft"),
                *_pairs(BOUNDARY, "bad", "bad-soft"),
            ]
        case "storefront.css":
            return [
                *_pairs(TEXT, "text", "bg", "surface", "soft", "bad-soft"),
                *_pairs(TEXT, "muted", "bg", "surface"),
                *_pairs(TEXT, "link", "bg", "surface"),
                *_pairs(TEXT, "bad", "surface"),
                *_pairs(TEXT, "on-accent", "accent"),
                *_pairs(TEXT, "on-plate", "plate"),
                *_pairs(BOUNDARY, "edge", "bg", "surface"),
                *_pairs(BOUNDARY, "accent-edge", "bg", "surface"),
            ]
        case "staff.css":
            return [
                *_pairs(TEXT, "text", "bg", "surface", "accent-soft"),
                *_pairs(TEXT, "text", "warn-soft", "bad-soft"),
                # Muted text in the chosen option's row and one that differs.
                *_pairs(TEXT, "muted", "bg", "surface", "accent-soft", "warn-soft"),
                *_pairs(TEXT, "accent", "bg", "surface", "accent-soft"),
                *_pairs(TEXT, "on-accent", "accent"),
                *_pairs(TEXT, "good", "good-soft"),
                *_pairs(TEXT, "warn", "warn-soft"),
                *_pairs(TEXT, "bad", "surface", "bad-soft"),
                # An input: its own background inside, the panel or page outside.
                *_pairs(BOUNDARY, "edge", "bg", "surface"),
                *_pairs(BOUNDARY, "bad", "bg", "surface"),
                *_pairs(BOUNDARY, "accent", "bg", "surface", "accent-soft"),
                *_pairs(BOUNDARY, "warn", "warn-soft"),
                *_pairs(BOUNDARY, "bad", "bad-soft"),
                *_pairs(BOUNDARY, "s-goods", "surface"),
                *_pairs(BOUNDARY, "s-fees", "surface"),
                *_pairs(BOUNDARY, "s-ship", "surface"),
                *_pairs(BOUNDARY, "s-tax", "surface"),
            ]
        case _:
            raise AssertionError(f"{stylesheet}: list its pairs of colors here")


# The lines that part rows and panels, and the track of the share bar: seen
# or not, the page says the same.
DECORATION = "line"

ROOT = re.compile(r":root\s*\{([^}]*)\}")
RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
COLOR = re.compile(r"--([\w-]+):\s*(#[0-9a-f]{6})\s*;")
FOREGROUND = re.compile(r"(?<![\w-])color:\s*var\(--([\w-]+)\)")
BACKGROUND = re.compile(r"(?<![\w-])background:\s*var\(--([\w-]+)\)")
EDGE = re.compile(
    r"(?<![\w-])(?:border(?:-top|-bottom|-color)?|outline):[^;]*var\(--([\w-]+)\)"
)


def _luminance(color: str) -> float:
    channels: list[float] = []
    for offset in (1, 3, 5):
        channel = int(color[offset : offset + 2], 16) / 255
        if channel <= 0.04045:
            channels.append(channel / 12.92)
        else:
            channels.append(((channel + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast(first: str, second: str) -> float:
    lighter = max(_luminance(first), _luminance(second))
    darker = min(_luminance(first), _luminance(second))
    return (lighter + 0.05) / (darker + 0.05)


def themes_of(css: str) -> list[dict[str, str]]:
    """The colors by name, light first; the dark block changes some."""
    themes: list[dict[str, str]] = []
    colors: dict[str, str] = {}
    for block in ROOT.findall(css):
        colors = colors | dict(COLOR.findall(block))
        themes.append(colors)
    return themes


def contrast_faults(css: str, pairs: list[Pair]) -> list[str]:
    faults: list[str] = []
    for theme, colors in zip(("light", "dark"), themes_of(css), strict=False):
        for pair in pairs:
            ratio = contrast(colors[pair.foreground], colors[pair.background])
            if ratio < pair.minimum:
                faults.append(
                    f"{theme}: {pair.foreground} on {pair.background} is"
                    f" {ratio:.2f}:1, needs {pair.minimum}:1"
                )
    return faults


def unlisted_colors(css: str, pairs: list[Pair]) -> list[str]:
    """What the rules use and the pairs leave out: a text color or an edge on
    no background, a background under nothing, and a rule's own two together."""
    together: set[str] = set()  # "text on surface"
    text_colors: set[str] = set()
    backgrounds: set[str] = set()
    edges = {DECORATION}
    for pair in pairs:
        edges.add(pair.foreground)  # a color text may have, an edge may too
        if pair.minimum == TEXT:
            together.add(f"{pair.foreground} on {pair.background}")
            text_colors.add(pair.foreground)
            backgrounds.add(pair.background)
    faults: list[str] = []
    for selector, declarations in RULE.findall(ROOT.sub("", css)):
        rule = " ".join(selector.split())
        front = FOREGROUND.findall(declarations)
        back = BACKGROUND.findall(declarations)
        for color in front:
            if color not in text_colors:
                faults.append(f"{rule}: text in {color}")
        for color in back:
            if color not in backgrounds | edges:
                faults.append(f"{rule}: background {color}")
        if front and back and f"{front[-1]} on {back[-1]}" not in together:
            faults.append(f"{rule}: {front[-1]} on {back[-1]}")
        for color in EDGE.findall(declarations):
            if color not in edges:
                faults.append(f"{rule}: edge in {color}")
            is_control = re.search(r"(?<![\w.-])(?:input|select|button)\b", rule)
            if color == DECORATION and is_control:
                faults.append(f"{rule}: a control's edge in {color}")
    return faults


def test_every_pair_of_colors_has_the_contrast_it_needs() -> None:
    faults: list[str] = []
    for stylesheet in sorted(CSS.glob("*.css")):
        css = re.sub(r"/\*.*?\*/", "", stylesheet.read_text(), flags=re.DOTALL)
        pairs = pairs_of(stylesheet.name)
        for fault in contrast_faults(css, pairs) + unlisted_colors(css, pairs):
            faults.append(f"{stylesheet.name}: {fault}")
    assert faults == []


def test_the_contrast_check_finds_a_weak_pair_and_an_unlisted_one() -> None:
    root = ":root { --bg: #ffffff; --text: #000000; --pale: #aaaaaa; }"
    dark = "@media (prefers-color-scheme: dark) { :root { --bg: #111111; } }"
    listed = _pairs(TEXT, "text", "bg")
    assert contrast("#000000", "#ffffff") == 21
    assert contrast_faults(root, listed) == []
    assert contrast_faults(root + dark, listed) == [
        "dark: text on bg is 1.11:1, needs 4.5:1"
    ]
    assert unlisted_colors("p { color: var(--text); }", listed) == []
    assert unlisted_colors("p { color: var(--pale); }", listed) == ["p: text in pale"]
    assert unlisted_colors("p { background: var(--pale); }", listed) == [
        "p: background pale"
    ]
    assert unlisted_colors("input { border: 1px solid var(--line); }", listed) == [
        "input: a control's edge in line"
    ]
