"""Ground-plane polygon checks shared by camera routes and attention profiles."""

from collections.abc import Sequence
from typing import Protocol


class GroundPoint(Protocol):
    x: float
    z: float


def simple_region(region: Sequence[GroundPoint]) -> bool:
    vertices = [(point.x, point.z) for point in region]
    if len(vertices) < 3 or len(set(vertices)) != len(vertices):
        return False
    edges = list(zip(vertices, vertices[1:] + vertices[:1]))
    if abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in edges)) < 1e-9:
        return False
    def cross(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    def on_segment(a, b, c):
        return abs(cross(a, b, c)) < 1e-9 and all(min(a[i], b[i]) <= c[i] <= max(a[i], b[i]) for i in (0, 1))
    for index, (a, b) in enumerate(edges):
        for other, (c, d) in enumerate(edges[index + 1:], index + 1):
            if other == index + 1 or (index == 0 and other == len(edges) - 1):
                continue
            if (cross(a, b, c) * cross(a, b, d) < 0 and cross(c, d, a) * cross(c, d, b) < 0
                    or any((on_segment(a, b, c), on_segment(a, b, d), on_segment(c, d, a), on_segment(c, d, b)))):
                return False
    return True
