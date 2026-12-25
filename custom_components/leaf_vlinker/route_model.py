"""Route planner: vehicle models – consumption, charging curves, battery temperature.

Pure Python, no Home Assistant imports. All energies are at the battery (kWh).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

G = 9.81


def lerp_table(table: list[tuple[float, float]], x: float) -> float:
    """Linear interpolation in a sorted (x, y) table, clamped at both ends."""
    if x <= table[0][0]:
        return table[0][1]
    for (x0, y0), (x1, y1) in zip(table, table[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return table[-1][1]


@dataclass(frozen=True)
class VehicleProfile:
    key: str
    name: str
    connector: str  # "chademo" | "ccs"
    usable_kwh: float  # default if HA gives no better value
    mass_kg: float  # incl. driver
    cda: float  # drag coefficient × frontal area (m²)
    crr: float
    drive_eff: float  # battery → wheel
    regen_eff: float  # wheel → battery when braking/downhill
    aux_base_kw: float  # electronics, lights, fans
    heat_kw_per_k: float  # heat pump: extra kW per K below 18 °C
    aux_max_kw: float
    dc_curve: list[tuple[float, float]]  # SOC % → kW (warm battery, strong charger)
    temp_limit: list[tuple[float, float]]  # battery °C → max kW (cold and hot limits)
    charge_heat_k_per_kwh: float  # battery warming per kWh charged at 50 kW
    drive_heat_k_per_kwh: float  # battery warming per kWh driven at 20 kW
    cool_tau_h: float  # cooling time constant towards ambient
    rapidgate: bool = False
    cooling_max_c: float | None = None  # liquid cooling holds the pack at about this temperature
    default_cruise_kmh: float = 120
    default_max_soc: float = 90
    default_min_power_kw: float = 40
    evcc_vehicle: str = ""
    notes: list[str] = field(default_factory=list)


LEAF = VehicleProfile(
    key="leaf",
    name="Nissan Leaf ZE1 40 kWh",
    connector="chademo",
    usable_kwh=36.0,
    mass_kg=1580 + 80,
    cda=0.28 * 2.27,
    crr=0.0105,
    drive_eff=0.88,
    regen_eff=0.62,
    aux_base_kw=0.30,
    heat_kw_per_k=0.08,
    aux_max_kw=3.0,
    dc_curve=[
        (0, 40),
        (10, 45),
        (50, 46),
        (55, 42),
        (60, 38),
        (70, 32),
        (80, 24),
        (85, 18),
        (90, 12),
        (95, 7),
        (100, 3),
    ],
    # cold battery charges slowly, hot battery (no active cooling) triggers "Rapidgate"
    temp_limit=[
        (-5, 18),
        (0, 24),
        (5, 30),
        (10, 38),
        (15, 46),
        (30, 46),
        (35, 44),
        (40, 33),
        (45, 25),
        (50, 18),
        (55, 13),
        (60, 10),
    ],
    charge_heat_k_per_kwh=0.55,
    drive_heat_k_per_kwh=0.25,
    cool_tau_h=6.0,
    rapidgate=True,
    default_cruise_kmh=110,
    default_max_soc=90,
    default_min_power_kw=40,
    evcc_vehicle="db:14",
)

MG4 = VehicleProfile(
    key="mg4",
    name="MG4 Luxury 64 kWh",
    connector="ccs",
    usable_kwh=61.7,
    mass_kg=1685 + 80,
    cda=0.287 * 2.36,
    crr=0.0100,
    drive_eff=0.90,
    regen_eff=0.66,
    aux_base_kw=0.30,
    heat_kw_per_k=0.07,
    aux_max_kw=3.0,
    dc_curve=[
        (0, 90),
        (5, 110),
        (10, 125),
        (20, 135),
        (40, 132),
        (50, 115),
        (60, 100),
        (70, 85),
        (80, 65),
        (85, 45),
        (90, 30),
        (95, 18),
        (100, 6),
    ],
    # liquid-cooled; cold battery limits the power (no manual preconditioning on MY2023)
    temp_limit=[
        (-10, 20),
        (0, 35),
        (5, 50),
        (10, 70),
        (15, 95),
        (20, 135),
        (45, 135),
        (55, 80),
    ],
    charge_heat_k_per_kwh=0.30,
    drive_heat_k_per_kwh=0.15,
    cool_tau_h=4.0,
    cooling_max_c=38.0,
    default_cruise_kmh=120,
    default_max_soc=90,
    default_min_power_kw=50,
    evcc_vehicle="db:8",
)

PROFILES: dict[str, VehicleProfile] = {LEAF.key: LEAF, MG4.key: MG4}


def air_density(temp_c: float) -> float:
    return 1.293 * 273.15 / (273.15 + temp_c)


def aux_power(p: VehicleProfile, temp_c: float) -> float:
    """Average auxiliary load (kW): heat pump below 18 °C, a little AC above 26 °C."""
    heat = max(0.0, 18.0 - temp_c) * p.heat_kw_per_k
    cool = max(0.0, temp_c - 26.0) * 0.06
    return min(p.aux_max_kw, p.aux_base_kw + heat + cool)


def segment_energy(
    p: VehicleProfile,
    dist_km: float,
    speed_kmh: float,
    dh_m: float = 0.0,
    temp_c: float = 15.0,
    headwind_ms: float = 0.0,
    wet: bool = False,
    payload_kg: float = 0.0,
    batt_temp_c: float | None = None,
) -> float:
    """Battery energy (kWh) for one stretch of road; negative when it regenerates."""
    if dist_km <= 0:
        return 0.0
    v = max(1.0, speed_kmh) / 3.6
    m = p.mass_kg + payload_kg
    crr = p.crr * (1.15 if wet else 1.0) * (1.0 + max(0.0, 10.0 - temp_c) * 0.004)
    f_roll = m * G * crr
    va = v + headwind_ms
    f_aero = 0.5 * air_density(temp_c) * p.cda * va * abs(va)
    e_road = (f_roll + f_aero) * dist_km * 1000.0  # J
    e_grade = m * G * dh_m
    # stop-and-go: accelerating again after junctions, roughly per km at low speeds
    share = 0.6 if speed_kmh < 60 else 0.25 if speed_kmh < 85 else 0.03
    e_accel = 0.5 * m * v * v * share * dist_km
    e_mech = (e_road + e_grade + e_accel) / 3.6e6  # kWh
    e_batt = e_mech / p.drive_eff if e_mech > 0 else e_mech * p.regen_eff
    hours = dist_km / max(1.0, speed_kmh)
    e_batt += aux_power(p, temp_c) * hours
    bt = temp_c if batt_temp_c is None else batt_temp_c
    if e_batt > 0:
        e_batt *= 1.0 + max(0.0, 15.0 - bt) * 0.006  # cold cells: more internal loss
    return e_batt


def charge_power(
    p: VehicleProfile, soc: float, batt_temp_c: float, station_kw: float
) -> float:
    return max(
        1.0,
        min(
            lerp_table(p.dc_curve, soc),
            lerp_table(p.temp_limit, batt_temp_c),
            station_kw,
        ),
    )


@dataclass
class ChargeResult:
    minutes: float
    kwh: float  # into the battery
    temp_end: float
    avg_kw: float
    max_kw: float
    limited_by_temp: bool


def _cap(p: VehicleProfile, t: float) -> float:
    return min(t, p.cooling_max_c) if p.cooling_max_c is not None else t


def charge_session(
    p: VehicleProfile,
    soc_from: float,
    soc_to: float,
    capacity_kwh: float,
    batt_temp_c: float,
    station_kw: float,
) -> ChargeResult:
    """Simulate a DC charge in 1 % steps, including warming of the battery."""
    if soc_to <= soc_from:
        return ChargeResult(0.0, 0.0, batt_temp_c, 0.0, 0.0, False)
    t = batt_temp_c
    minutes = kwh = 0.0
    max_kw = 0.0
    temp_limited = False
    soc = soc_from
    while soc < soc_to - 1e-9:
        step = min(1.0, soc_to - soc)
        e = capacity_kwh * step / 100.0
        curve = min(lerp_table(p.dc_curve, soc + step / 2), station_kw)
        kw = charge_power(p, soc + step / 2, t, station_kw)
        if kw < curve - 0.5:
            temp_limited = True
        minutes += e / kw * 60.0
        kwh += e
        max_kw = max(max_kw, kw)
        t = _cap(p, t + e * p.charge_heat_k_per_kwh * (kw / 50.0))
        soc += step
    return ChargeResult(
        minutes,
        kwh,
        t,
        kwh / (minutes / 60.0) if minutes else 0.0,
        max_kw,
        temp_limited,
    )


def soc_after_charge(
    p: VehicleProfile,
    soc_from: float,
    minutes: float,
    capacity_kwh: float,
    batt_temp_c: float,
    station_kw: float,
) -> float:
    """Inverse: SOC reached after a given time (used for live charging estimates)."""
    t, soc, left = batt_temp_c, soc_from, minutes
    while left > 0 and soc < 100:
        kw = charge_power(p, soc + 0.5, t, station_kw)
        e = capacity_kwh / 100.0
        need = e / kw * 60.0
        if need > left:
            return soc + left / need
        left -= need
        soc += 1
        t = _cap(p, t + e * p.charge_heat_k_per_kwh * (kw / 50.0))
    return min(100.0, soc)


def drive_heating(
    p: VehicleProfile, batt_temp_c: float, ambient_c: float, kwh: float, hours: float
) -> float:
    """Battery temperature after driving: warms with the energy drawn, cools towards ambient."""
    if hours <= 0:
        return batt_temp_c
    avg_kw = max(0.0, kwh) / hours
    t = _cap(p, batt_temp_c + max(0.0, kwh) * p.drive_heat_k_per_kwh * (avg_kw / 20.0))
    return cool_down(p, t, ambient_c, hours)


def cool_down(
    p: VehicleProfile, batt_temp_c: float, ambient_c: float, hours: float
) -> float:
    if hours <= 0:
        return batt_temp_c
    return ambient_c + (batt_temp_c - ambient_c) * math.exp(-hours / p.cool_tau_h)
