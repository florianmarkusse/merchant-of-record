"""A shop's description, which is foreign HTML, as text of our own
(docs/design-storefront.md §5). It keeps paragraphs, lists and bold and nothing else:

    a paragraph per block, a blank line between two blocks
    `- ` before each item of a list, the items on lines of their own
    `**` around bold; a `*` or `\\` of the shop's own has a `\\` before it

What comes out is text, never markup: whoever shows it escapes it as any other. Pure."""

import re
from html.parser import HTMLParser


# Their content is no text of the page.
_SKIPPED = ("script", "style", "template", "noscript", "iframe", "svg")
_BOLD = ("b", "strong")
_ITEM = "li"
_INLINE = (
    "a",
    "abbr",
    "cite",
    "code",
    "em",
    "font",
    "i",
    "img",
    "ins",
    "mark",
    "q",
    "small",
    "span",
    "sub",
    "sup",
    "time",
    "u",
    "wbr",
    *_BOLD,
)
_SPACE = re.compile(r"\s+")
_NOT_TEXT = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")


class _Reader(HTMLParser):
    """The standard library's parser is made to be inherited from."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self.items: list[bool] = []  # which of them are of a list
        self.parts: list[str] = []
        self.in_item = False
        self.bold = 0
        self.skipping = 0

    def end_block(self) -> None:
        text = _SPACE.sub(" ", "".join(self.parts)).strip()
        # Bold runs that touch are one, and one of spaces alone is none.
        text = text.replace("****", "")
        self.parts = []
        if text.replace("*", "").strip() == "" and "\\" not in text:
            return
        self.blocks.append(text)
        self.items.append(self.in_item)

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in _SKIPPED:
            self.skipping += 1
        elif tag in _BOLD:
            self.bold += 1
        elif tag not in _INLINE:
            self.end_block()
            self.in_item = tag == _ITEM or (self.in_item and tag not in ("ul", "ol"))

    def handle_startendtag(self, tag: str, attrs: object) -> None:
        if tag not in _INLINE and tag not in _SKIPPED:
            self.end_block()

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED:
            self.skipping = max(self.skipping - 1, 0)
        elif tag in _BOLD:
            self.bold = max(self.bold - 1, 0)
        elif tag not in _INLINE:
            self.end_block()
            if tag in (_ITEM, "ul", "ol"):
                self.in_item = False

    def handle_data(self, data: str) -> None:
        if self.skipping > 0:
            return
        text = _NOT_TEXT.sub("", data).replace("\\", "\\\\").replace("*", "\\*")
        if self.bold == 0 or text.strip() == "":
            self.parts.append(text)
            return
        inner = text.strip()
        before = " " if text[0].isspace() else ""
        after = " " if text[-1].isspace() else ""
        self.parts.append(f"{before}**{inner}**{after}")


def text_of_html(html: str) -> str:
    reader = _Reader()
    reader.feed(html)
    reader.close()
    reader.end_block()
    text = ""
    was_item = False
    for block, is_item in zip(reader.blocks, reader.items, strict=True):
        if text:
            text += "\n" if is_item and was_item else "\n\n"
        text += f"- {block}" if is_item else block
        was_item = is_item
    return text
