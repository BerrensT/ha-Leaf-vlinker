"""Route planner: geometry helpers (pure Python, no Home Assistant imports)."""

from __future__ import annotations

import math
from collections.abc import Sequence

EARTH_KM = 6371.0088
Point = tuple[float, float]  # (lat, lon)


def haversine(a: Point, b: Point) -> float:
    """Great-circle distance in km."""
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (
        math.sin((la2 - la1) / 2) ** 2
        + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    )
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(h)))


def bearing(a: Point, b: Point) -> float:
    """Initial course from a to b in degrees (0 = north, 90 = east)."""
    la1, la2 = math.radians(a[0]), math.radians(b[0])
    dlo = math.radians(b[1] - a[1])
    x = math.sin(dlo) * math.cos(la2)
    y = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def cumulative(points: Sequence[Point]) -> list[float]:
    out = [0.0]
    for i in range(1, len(points)):
        out.append(out[-1] + haversine(points[i - 1], points[i]))
    return out


def interpolate(
    points: Sequence[Point], cum: Sequence[float], s: float, hint: int = 0
) -> tuple[Point, int]:
    """Point at distance s (km) along the line; returns (point, segment index)."""
    if s <= 0:
        return points[0], 0
    if s >= cum[-1]:
        return points[-1], len(points) - 2
    i = max(0, min(hint, len(cum) - 2))
    while i > 0 and cum[i] > s:
        i -= 1
    while i < len(cum) - 2 and cum[i + 1] < s:
        i += 1
    seg = cum[i + 1] - cum[i]
    f = 0.0 if seg <= 0 else (s - cum[i]) / seg
    a, b = points[i], points[i + 1]
    return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f), i


def _xy(p: Point, lat0: float) -> tuple[float, float]:
    k = math.pi / 180 * EARTH_KM
    return p[1] * k * math.cos(math.radians(lat0)), p[0] * k


def project(
    points: Sequence[Point],
    cum: Sequence[float],
    p: Point,
    start: int = 0,
    end: int | None = None,
) -> tuple[float, float, int]:
    """Nearest position on the line: (s along line in km, distance to line in km, segment)."""
    end = len(points) - 1 if end is None else min(end, len(points) - 1)
    best = (0.0, float("inf"), 0)
    px, py = _xy(p, p[0])
    for i in range(max(0, start), max(start + 1, end)):
        if i + 1 >= len(points):
            break
        ax, ay = _xy(points[i], p[0])
        bx, by = _xy(points[i + 1], p[0])
        dx, dy = bx - ax, by - ay
        ll = dx * dx + dy * dy
        t = (
            0.0
            if ll == 0
            else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / ll))
        )
        qx, qy = ax + t * dx, ay + t * dy
        d = math.hypot(px - qx, py - qy)
        if d < best[1]:
            best = (cum[i] + t * (cum[i + 1] - cum[i]), d, i)
    return best


def simplify(points: Sequence[Point], tolerance_km: float) -> list[int]:
    """Douglas-Peucker; returns the indices of the points to keep (iterative, no recursion limit)."""
    n = len(points)
    if n < 3:
        return list(range(n))
    lat0 = points[0][0]
    xy = [_xy(p, lat0) for p in points]
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay = xy[a]
        bx, by = xy[b]
        dx, dy = bx - ax, by - ay
        ll = dx * dx + dy * dy
        worst, idx = -1.0, -1
        for i in range(a + 1, b):
            px, py = xy[i]
            if ll == 0:
                d = math.hypot(px - ax, py - ay)
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / ll))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > worst:
                worst, idx = d, i
        if worst > tolerance_km and idx > 0:
            keep[idx] = True
            stack.append((a, idx))
            stack.append((idx, b))
    return [i for i in range(n) if keep[i]]


def simplify_to(points: Sequence[Point], max_points: int) -> list[int]:
    """Simplify until at most max_points remain."""
    tol = 0.02
    idx = simplify(points, tol)
    while len(idx) > max_points:
        tol *= 1.6
        idx = simplify(points, tol)
    return idx


def encode_polyline(points: Sequence[Point], precision: int = 5) -> str:
    """Google encoded polyline (used by Open Charge Map)."""
    factor = 10**precision
    out: list[str] = []
    plat = plon = 0
    for lat, lon in points:
        ilat, ilon = round(lat * factor), round(lon * factor)
        for v in (ilat - plat, ilon - plon):
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        plat, plon = ilat, ilon
    return "".join(out)


def headwind(course_deg: float, wind_from_deg: float, wind_ms: float) -> float:
    """Wind component against the direction of travel (m/s, negative = tailwind)."""
    return wind_ms * math.cos(math.radians(wind_from_deg - course_deg))


def parse_latlon(text: str) -> Point | None:
    """'50.62, 8.07' → (50.62, 8.07)."""
    parts = text.replace(";", ",").split(",")
    if len(parts) != 2:
        return None
    try:
        lat, lon = float(parts[0].strip()), float(parts[1].strip())
    except ValueError:
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon
    return None
