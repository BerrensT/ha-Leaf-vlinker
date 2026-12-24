"""Route planner: choose the charging stops (pure Python).

Label-setting search over (charger, arrival SOC): each label is a way to arrive at a
charger; from there the car charges just enough for the next charger or the
destination (or 10/20 points more, if charging here is faster than later) and drives
on. Cost = driving + detour + charging time + a fixed time per stop. Pareto pruning
keeps only labels that are faster or arrive with more charge.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from functools import lru_cache

from .route_model import VehicleProfile, charge_session, drive_heating, segment_energy

FLOOR_SOC = 3.0  # never plan below this anywhere along a leg (hills)


@dataclass
class Node:
    idx: int  # index into the route profile
    s: float  # km along the route
    power_kw: float = 0.0
    detour_km: float = 0.0  # one way, from the route to the charger
    detour_min: float = 0.0  # one way
    preferred: bool = False
    ref: object = None  # the charger dict


@dataclass
class Profile:
    s: list[float]
    cum_e: list[float]  # kWh, already including the consumption factor
    cum_t: list[float]  # hours
    ambient: list[float]  # °C at each point


@dataclass
class Params:
    capacity_kwh: float
    soc_start: float
    batt_temp: float
    min_soc_charger: float = 10.0
    min_soc_dest: float = 15.0
    max_soc: float = 90.0
    stop_overhead_min: float = 4.0
    stop_penalty_min: float = 0.0
    preferred_bonus_min: float = 3.0
    factor: float = 1.0  # applied to detours (route energy already includes it)
    extra_soc_steps: tuple[float, ...] = (0.0, 10.0, 20.0)


@dataclass
class Stop:
    node: Node
    soc_arrive: float
    soc_depart: float
    temp_arrive: float
    temp_depart: float
    charge_min: float
    charge_kwh: float
    avg_kw: float
    temp_limited: bool


@dataclass
class Solution:
    stops: list[Stop]
    soc_dest: float
    temp_dest: float
    total_min: float
    drive_min: float
    charge_min: float
    detour_km: float = 0.0
    legs_soc: list[tuple[float, float, float]] = field(
        default_factory=list
    )  # (s_from, soc_dep, soc_arr)


def _cached_charge(profile: VehicleProfile):
    @lru_cache(maxsize=200_000)
    def run(power: int, soc_from: int, soc_to: int, temp: int, cap10: int):
        r = charge_session(
            profile, soc_from / 2, soc_to / 2, cap10 / 10, temp / 2, power
        )
        return r.minutes, r.kwh, r.temp_end, r.avg_kw, r.limited_by_temp

    return run


def optimize(
    vehicle: VehicleProfile, prof: Profile, chargers: list[Node], p: Params
) -> Solution | None:
    total = len(prof.s) - 1
    start = Node(idx=0, s=0.0)
    dest = Node(idx=total, s=prof.s[-1])
    nodes = [start] + sorted(chargers, key=lambda n: n.s) + [dest]
    n = len(nodes)
    cap = p.capacity_kwh
    charge = _cached_charge(vehicle)

    det_e = [0.0] * n
    det_h = [0.0] * n
    for k in range(1, n - 1):
        nd = nodes[k]
        det_e[k] = (
            segment_energy(vehicle, nd.detour_km, 40, temp_c=prof.ambient[nd.idx])
            * p.factor
        )
        det_h[k] = nd.detour_min / 60.0

    # running maximum of cumulative energy for the "peak" check (hills on a leg)
    cum = prof.cum_e

    def leg(i: int, j: int) -> tuple[float, float, float]:
        a, b = nodes[i].idx, nodes[j].idx
        e = cum[b] - cum[a] + det_e[i] + det_e[j]
        peak = max(cum[a : b + 1]) - cum[a] + det_e[i] if b >= a else 0.0
        h = prof.cum_t[b] - prof.cum_t[a] + det_h[i] + det_h[j]
        return e, max(e, peak), h

    usable = cap * (p.max_soc - min(p.min_soc_charger, p.min_soc_dest)) / 100.0
    legs: dict[tuple[int, int], tuple[float, float, float]] = {}
    for i in range(n - 1):
        for j in range(i + 1, n):
            e, peak, h = leg(i, j)
            if i == 0:
                limit = cap * p.soc_start / 100.0
            else:
                limit = usable + 1e-6
            if e > limit and cum[nodes[j].idx] - cum[nodes[i].idx] > 0:
                # beyond reach; later nodes are even further (energy rises on average)
                if cum[nodes[j].idx] - cum[nodes[i].idx] > limit * 1.3:
                    break
                continue
            legs[(i, j)] = (e, peak, h)

    # label: (cost, counter, node, soc_arr, temp_arr, time_h, parent_label)
    labels: list[tuple] = []
    best: list[list[tuple[float, float]]] = [[] for _ in range(n)]
    heap: list[tuple[float, int]] = []

    def push(
        cost: float,
        node: int,
        soc: float,
        temp: float,
        parent: int,
        dep: float,
        ch: tuple | None,
        h: float,
    ):
        for c0, s0 in best[node]:
            if c0 <= cost + 1e-9 and s0 >= soc - 0.25:
                return
        best[node] = [
            (c0, s0) for c0, s0 in best[node] if not (cost <= c0 and soc >= s0 - 0.25)
        ] + [(cost, soc)]
        labels.append((cost, node, soc, temp, parent, dep, ch, h))
        heapq.heappush(heap, (cost, len(labels) - 1))

    push(0.0, 0, p.soc_start, p.batt_temp, -1, p.soc_start, None, 0.0)
    goal = -1
    while heap:
        cost, lid = heapq.heappop(heap)
        _, i, soc_a, temp_a, _, _, _, _ = labels[lid]
        if i == n - 1:
            goal = lid
            break
        for j in range(i + 1, n):
            lg = legs.get((i, j))
            if lg is None:
                continue
            e, peak, h = lg
            target = p.min_soc_dest if j == n - 1 else p.min_soc_charger
            need = max(target + e / cap * 100.0, FLOOR_SOC + peak / cap * 100.0)
            if i == 0:
                options = [soc_a] if soc_a + 1e-6 >= need else []
            else:
                d_min = max(soc_a, need)
                if d_min > p.max_soc + 1e-6:
                    continue
                options = sorted({min(p.max_soc, d_min + x) for x in p.extra_soc_steps})
            for d in options:
                ch = None
                c_min = 0.0
                temp_d = temp_a
                if i > 0:
                    nd = nodes[i]
                    lo, hi = int(soc_a * 2), int(round(d * 2 + 0.49))
                    ch = charge(
                        int(nd.power_kw), lo, hi, int(temp_a * 2), int(cap * 10)
                    )
                    c_min = (
                        ch[0]
                        + p.stop_overhead_min
                        + p.stop_penalty_min
                        - (p.preferred_bonus_min if nd.preferred else 0.0)
                    )
                    temp_d = ch[2]
                soc_j = d - e / cap * 100.0
                temp_j = drive_heating(
                    vehicle, temp_d, prof.ambient[nodes[j].idx], max(0.0, e), h
                )
                push(cost + c_min + h * 60.0, j, soc_j, temp_j, lid, d, ch, h)
    if goal < 0:
        return None

    # walk back
    chain = []
    lid = goal
    while lid >= 0:
        chain.append(labels[lid])
        lid = labels[lid][4]
    chain.reverse()
    stops: list[Stop] = []
    drive_min = charge_min = 0.0
    legs_soc = []
    for k in range(1, len(chain)):
        prev, cur = chain[k - 1], chain[k]
        _, i, soc_a, temp_a, _, _, _, _ = prev
        _, _, soc_j, _, _, dep, ch, h = cur
        drive_min += h * 60.0
        legs_soc.append((nodes[i].s, dep, soc_j))
        if i > 0 and ch is not None:
            stops.append(
                Stop(
                    node=nodes[i],
                    soc_arrive=soc_a,
                    soc_depart=dep,
                    temp_arrive=temp_a,
                    temp_depart=ch[2],
                    charge_min=ch[0],
                    charge_kwh=ch[1],
                    avg_kw=ch[3],
                    temp_limited=ch[4],
                )
            )
            charge_min += ch[0] + p.stop_overhead_min
    last = chain[-1]
    return Solution(
        stops=stops,
        soc_dest=last[2],
        temp_dest=last[3],
        total_min=drive_min + charge_min,
        drive_min=drive_min,
        charge_min=charge_min,
        detour_km=sum(2 * s.node.detour_km for s in stops),
        legs_soc=legs_soc,
    )


def soc_needed_direct(prof: Profile, capacity_kwh: float, min_soc_dest: float) -> float:
    """SOC at departure that reaches the destination without a stop."""
    peak = max(prof.cum_e) - prof.cum_e[0]
    e = prof.cum_e[-1] - prof.cum_e[0]
    return max(
        min_soc_dest + e / capacity_kwh * 100.0, FLOOR_SOC + peak / capacity_kwh * 100.0
    )
