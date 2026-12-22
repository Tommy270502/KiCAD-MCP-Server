"""New footprints of a sync lie in rows beside the board, never on each other."""

from commands.board_layout import tidy_blocks


def _boxes(placed, boxes):
    return [(x + b[0], y + b[1], x + b[2], y + b[3]) for (i, x, y) in placed for b in [boxes[i]]]


def _overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


SIZES = {f"R{i}": (-1.0, -0.5, 1.0 + i % 3, 0.5 + i % 2) for i in range(20)}
SIZES["U1"] = (-24.0, -27.7, 24.0, 13.4)


def _lay(left):
    groups = [("/", [(k, SIZES[k]) for k in list(SIZES)[:12]]), ("/Power", [])]
    groups.append(("/Radio", [(k, SIZES[k]) for k in list(SIZES)[12:]]))
    return tidy_blocks(groups, left, 80.0 if left else 0.0)


def test_no_overlap_and_right_of_what_is_there():
    placed = _lay(155.0)
    boxes = _boxes(placed, SIZES)
    assert len(placed) == len(SIZES)
    assert not any(_overlap(a, b) for i, a in enumerate(boxes) for b in boxes[i + 1 :])
    assert min(b[0] for b in boxes) >= 155.0 and min(b[1] for b in boxes) >= 80.0


def test_sheets_are_separate_blocks():
    placed = {i: x for i, x, _ in _lay(155.0)}
    first = [placed[k] + SIZES[k][2] for k in list(SIZES)[:12]]
    second = [placed[k] + SIZES[k][0] for k in list(SIZES)[12:]]
    assert max(first) < min(second)


def test_around_the_origin_without_an_outline():
    boxes = _boxes(_lay(None), SIZES)
    assert abs(min(b[0] for b in boxes) + max(b[2] for b in boxes)) < 1.0
    assert abs(min(b[1] for b in boxes) + max(b[3] for b in boxes)) < 1.0
