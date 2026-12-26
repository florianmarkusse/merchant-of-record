"""Which box a cart goes in (docs/design-storefront.md §4), for any boxes."""

from hypothesis import given, strategies

from mor.catalog.boxes import Box, box_for, packed


# Small ranges, so that boxes of one size, or one weight, come up.
sides = strategies.integers(min_value=1, max_value=4)
all_boxes = strategies.lists(
    strategies.builds(
        Box,
        name=strategies.sampled_from(("A", "B", "C")),
        length_mm=sides,
        width_mm=sides,
        height_mm=sides,
        weight_g=strategies.integers(min_value=0, max_value=3),
        max_goods_g=strategies.integers(min_value=1, max_value=10),
    ),
    max_size=6,
)


def _volume(box: Box) -> int:
    return box.length_mm * box.width_mm * box.height_mm


@given(boxes=all_boxes, goods_g=strategies.integers(min_value=1, max_value=12))
def test_the_box_takes_the_goods_and_no_smaller_or_lighter_one_does(
    boxes: list[Box], goods_g: int
) -> None:
    found = box_for(tuple(boxes), goods_g)
    if found is None:
        for box in boxes:
            assert box.max_goods_g < goods_g
        return
    assert found.max_goods_g >= goods_g
    for box in boxes:
        if box.max_goods_g < goods_g:
            continue
        assert _volume(box) >= _volume(found)
        if _volume(box) == _volume(found):
            assert box.weight_g >= found.weight_g
    assert packed(found, goods_g).weight_g == found.weight_g + goods_g
