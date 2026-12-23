"""A QR code as inline SVG, drawn on the server (docs/design-payments.md §4):
no image file, no script, no `data:` URL for the CSP to allow. segno
makes the matrix; the SVG is built from elements like any markup of ours."""

import segno
from html_builder import Html, path, rect, svg


QUIET_ZONE = 4  # modules of light border the QR standard asks for


def qr_svg(text: str, label: str) -> Html:
    """Dark modules as one path, one unit per module."""
    matrix = segno.make(text, error="m").matrix
    size = len(matrix) + 2 * QUIET_ZONE
    moves: list[str] = []
    for y, row in enumerate(matrix):
        for x, dark in enumerate(row):
            if dark:
                moves.append(f"M{x + QUIET_ZONE},{y + QUIET_ZONE}h1v1h-1z")
    return svg(
        {
            "xmlns": "http://www.w3.org/2000/svg",
            "viewBox": f"0 0 {size} {size}",
            "role": "img",
            "aria-label": label,
            "class": "qr",
            "shape-rendering": "crispEdges",
        },
        rect({"width": str(size), "height": str(size), "fill": "#ffffff"}),
        path({"d": "".join(moves), "fill": "#000000"}),
    )
