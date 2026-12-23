# See ../__init__.pyi.

from collections.abc import Mapping

from openpyxl.cell.cell import Cell
from openpyxl.worksheet.dimensions import ColumnDimension

class Worksheet:
    freeze_panes: str | None
    # Makes a column's dimension when it is first asked for.
    @property
    def column_dimensions(self) -> Mapping[str, ColumnDimension]: ...
    @property
    def max_row(self) -> int: ...
    # Lists only: openpyxl refuses a bare string, which a `Sequence[str]` allows.
    def append(self, iterable: list[str] | list[str | int]) -> None: ...
    def cell(self, row: int, column: int, value: str | None = None) -> Cell: ...
    # A row by its number: openpyxl also takes a range, which nothing here asks.
    def __getitem__(self, key: int) -> tuple[Cell, ...]: ...
