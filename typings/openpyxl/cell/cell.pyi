# See ../__init__.pyi.

from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill

class Cell:
    alignment: Alignment
    comment: Comment | None
    fill: PatternFill
    font: Font
    @property
    def value(self) -> str | int | None: ...
