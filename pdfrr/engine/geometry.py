"""Boxes and matrices in PDF user space (points, y up)."""

from __future__ import annotations

from dataclasses import dataclass

Matrix = tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
FAR = 100_000.0  # beyond any page: "everything outside the crop"


@dataclass(frozen=True)
class Box:
    x0: float
    y0: float
    x1: float
    y1: float

    @staticmethod
    def of(values) -> Box:
        a, b, c, d = (float(v) for v in values)
        return Box(min(a, c), min(b, d), max(a, c), max(b, d))

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def empty(self) -> bool:
        return self.x1 <= self.x0 or self.y1 <= self.y0

    def corners(self) -> list[tuple[float, float]]:
        return [(self.x0, self.y0), (self.x1, self.y0), (self.x1, self.y1), (self.x0, self.y1)]

    def meets(self, o: Box) -> bool:
        return self.x0 < o.x1 and o.x0 < self.x1 and self.y0 < o.y1 and o.y0 < self.y1

    def contains(self, o: Box, slack: float = 0.0) -> bool:
        return (self.x0 - slack <= o.x0 and self.y0 - slack <= o.y0
                and self.x1 + slack >= o.x1 and self.y1 + slack >= o.y1)

    def clipped(self, o: Box) -> Box:
        return Box(max(self.x0, o.x0), max(self.y0, o.y0), min(self.x1, o.x1), min(self.y1, o.y1))

    def grown(self, d: float) -> Box:
        return Box(self.x0 - d, self.y0 - d, self.x1 + d, self.y1 + d)

    def transformed(self, m: Matrix) -> Box:
        return bounds([apply(m, p) for p in self.corners()])

    def as_tuple(self) -> tuple[float, float, float, float]:
        return self.x0, self.y0, self.x1, self.y1


def bounds(points) -> Box:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return Box(min(xs), min(ys), max(xs), max(ys))


def mul(a: Matrix, b: Matrix) -> Matrix:
    """Apply `a` first, then `b` (PDF's `a cm` inside a `b` space)."""
    return (
        a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
        a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
        a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5],
    )


def det(m: Matrix) -> float:
    return m[0] * m[3] - m[1] * m[2]


def inverse(m: Matrix) -> Matrix | None:
    d = det(m)
    if abs(d) < 1e-14:
        return None
    a, b, c, e, x, y = m
    return e / d, -b / d, -c / d, a / d, (c * y - e * x) / d, (b * x - a * y) / d


def apply(m: Matrix, p) -> tuple[float, float]:
    return m[0] * p[0] + m[2] * p[1] + m[4], m[1] * p[0] + m[3] * p[1] + m[5]


def outside(crop: Box) -> list[Box]:
    """The four boxes that cover everything around `crop`."""
    return [
        Box(-FAR, -FAR, crop.x0, FAR), Box(crop.x1, -FAR, FAR, FAR),
        Box(crop.x0, -FAR, crop.x1, crop.y0), Box(crop.x0, crop.y1, crop.x1, FAR),
    ]
