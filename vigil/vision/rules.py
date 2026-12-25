"""Geometry and timing rules. Points are normalised (x, y) with y pointing down; no state is kept here."""
from __future__ import annotations

import math
from typing import Sequence

Point = Sequence[float]


def anchor(box: Sequence[float]) -> tuple[float, float]:
    """Where an object touches the ground: the bottom centre of its box."""
    return box[0] + box[2] / 2, box[1] + box[3]


def in_polygon(p: Point, polygon: Sequence[Point]) -> bool:
    x, y = p[0], p[1]
    inside = False
    x1, y1 = polygon[-1]
    for x2, y2 in polygon:
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
        x1, y1 = x2, y2
    return inside


def _cross(a: Point, b: Point, p: Point) -> float:
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def side_of_line(p: Point, a: Point, b: Point, margin: float = 0.0) -> int:
    """-1 = left and 1 = right when looking from a to b on the screen; 0 = within `margin` of the line."""
    length = math.dist(a, b)
    distance = _cross(a, b, p) / length if length else 0.0
    return 0 if abs(distance) <= margin else (1 if distance > 0 else -1)


def line_crossing(p: Point, q: Point, a: Point, b: Point) -> str | None:
    """Direction in which the move p -> q crosses the segment a-b: 'a_to_b' (left to right), 'b_to_a' or None."""
    before, after = _cross(a, b, p), _cross(a, b, q)
    if (before < 0) == (after < 0) or not before or not after:
        return None
    if (_cross(p, q, a) < 0) == (_cross(p, q, b) < 0):
        return None  # passes the line beyond one of its ends
    return "a_to_b" if before < 0 else "b_to_a"


def loitered(entered: float, now: float, seconds: float) -> bool:
    return seconds > 0 and now - entered >= seconds
