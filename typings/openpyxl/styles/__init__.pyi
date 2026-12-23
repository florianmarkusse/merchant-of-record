# See ../__init__.pyi.

from typing import Literal

class Alignment:
    def __init__(self, *, wrap_text: bool, vertical: Literal["top"]) -> None: ...

class Font:
    def __init__(self, *, bold: bool) -> None: ...

class PatternFill:
    def __init__(
        self, *, start_color: str, end_color: str, fill_type: Literal["solid"]
    ) -> None: ...
