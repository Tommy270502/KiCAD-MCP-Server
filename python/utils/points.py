"""A position in a tool argument: ``[x, y]`` or ``{"x": .., "y": ..}``."""

from typing import Any, List, Optional

POSITION_SHAPES = '[x, y] or {"x": .., "y": ..}'


def xy(value: Any) -> Optional[List[float]]:
    """A point given in either form, as ``[x, y]``; None if it is neither.

    Every handler that takes a position reads it through this. Values are passed
    through as given: the writers format 100 as "100", so converting to float
    would change every coordinate in the file to "100.0".
    """
    if isinstance(value, dict):
        x, y = value.get("x"), value.get("y")
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        x, y = value
    else:
        return None
    if isinstance(x, bool) or isinstance(y, bool):
        return None
    if isinstance(x, (int, float)) and isinstance(y, (int, float)):
        return [x, y]
    return None


def as_point(value: Any) -> Any:
    """A point in either form as ``{"x": .., "y": ..}``; anything else unchanged."""
    point = xy(value)
    return value if point is None else {"x": point[0], "y": point[1]}
