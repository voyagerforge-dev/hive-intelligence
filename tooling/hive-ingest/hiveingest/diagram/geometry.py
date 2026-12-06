"""Which box a point of a drawing lies at. The only geometry the readers use."""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

Point = tuple[float, float]


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    width: float
    height: float

    @property
    def centre(self) -> Point:
        return self.x + self.width / 2, self.y + self.height / 2

    @property
    def area(self) -> float:
        return self.width * self.height

    def distance(self, point: Point) -> float:
        """From a point to the nearest point of the box. Zero inside it."""
        dx = max(self.x - point[0], 0.0, point[0] - self.x - self.width)
        dy = max(self.y - point[1], 0.0, point[1] - self.y - self.height)
        return math.hypot(dx, dy)

    def gap(self, other: Box) -> float:
        """Between the nearest points of two boxes. Zero when they touch or overlap."""
        dx = max(other.x - self.x - self.width, self.x - other.x - other.width, 0.0)
        dy = max(other.y - self.y - self.height, self.y - other.y - other.height, 0.0)
        return math.hypot(dx, dy)


def at_point(point: Point, boxes: Mapping[str, Box], tolerance: float) -> str | None:
    """The key of the box a point lies at: the nearest within `tolerance`, and of several that
    hold the point, the smallest. None when no box is that near."""
    near = [(box.distance(point), box.area, key) for key, box in boxes.items()]
    near = [entry for entry in near if entry[0] <= tolerance]
    return min(near)[2] if near else None
