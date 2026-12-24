"""A fake set of web services for the route planner tests.

Straight road north from 50.0 N / 8.0 E, motorway speed 110 km/h, gentle hills, 5 °C,
and a fast charger every `every_km` kilometres, 0.5 km off the road.
"""

import math
import time

from custom_components.leaf_vlinker.route_geo import haversine


class FakeApi:
    def __init__(self, every_km=40, power=50, offset_km=0.5, fail_weather=False):
        self.every = every_km
        self.power = power
        self.off = offset_km
        self.fail_weather = fail_weather
        self.calls = []
        self.loop_at: list = []  # charger points only reachable with a turning loop
        self.loop_km = 0.0

    async def route(self, pts, exclude=None):
        self.calls.append(("route", len(pts)))
        out = [pts[0]]
        seg_m, seg_s, legs = [], [], []
        for a, b in zip(pts, pts[1:]):
            legs.append(haversine(a, b) + (self.loop_km if (b[1] > 8.0 and b in self.loop_at) else 0.0))
            n = max(2, int(abs(b[0] - a[0]) * 111 / 0.5))
            for k in range(1, n + 1):
                p = (a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n)
                d = haversine(out[-1], p) * 1000
                out.append(p)
                seg_m.append(d)
                seg_s.append(d / (110 / 3.6))
        return {"points": out, "seg_m": seg_m, "seg_s": seg_s, "distance_km": sum(seg_m) / 1000,
                "duration_h": sum(seg_s) / 3600, "excluded": bool(exclude), "legs_km": legs}

    async def elevations(self, pts):
        return [200 + 50 * math.sin(i / 20) for i in range(len(pts))]

    async def weather(self, pts, days):
        if self.fail_weather:
            return None
        t0 = int(time.time() // 3600 * 3600) - 3600
        hours = 24 * max(2, days)
        return [{"time": [t0 + 3600 * h for h in range(hours)], "temp": [5.0] * hours, "wind": [3.0] * hours,
                 "wind_dir": [0.0] * hours, "rain": [0.0] * hours} for _ in pts]

    async def chargers(self, line, radius, connector):
        self.calls.append(("chargers", len(line)))
        top = max(p[0] for p in line)
        out = []
        k = 1
        while 50 + k * self.every / 111 < top:
            out.append({
                "id": f"osm:n{k}", "source": "OpenStreetMap", "lat": 50 + k * self.every / 111, "lon": 8.0 + self.off / 71,
                "name": f"Lader {k}", "operator": "EnBW" if k % 2 else "Ionity", "city": "", "power_kw": self.power,
                "power_known": True, "count": 2, "opening_hours": "", "customers_only": False, "ocm_id": None, "operational": None,
            })
            k += 1
        return out, []

    async def geocode(self, text):
        return (50.0 + 300 / 111, 8.0), text

    async def ocm_operational(self, ids):
        return {}
