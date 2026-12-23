"""Fault codes in German, with a plain assessment (harmlos / beobachten / werkstatt).

The titles are translations of the English service-manual titles in ``dtc_titles``.
The assessment is a rule of thumb from the code group, the control unit and the
status bits; it is no diagnosis and never replaces a workshop read-out.
"""

from __future__ import annotations

import re
from typing import Any

HARMLOS = "harmlos"
BEOBACHTEN = "beobachten"
WERKSTATT = "werkstatt"
LEVELS = (HARMLOS, BEOBACHTEN, WERKSTATT)

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^Cell over discharge module (\d+)$"), r"Zelle tiefentladen, Modul \1"),
    (re.compile(r"^Cell over voltage module (\d+)$"), r"Zellspannung zu hoch, Modul \1"),
    (re.compile(r"^ASIC(\d) UART diag func$"), r"Zellüberwachung \1 (ASIC): Datenleitung"),
    (re.compile(r"^ASIC(\d) bypass SW$"), r"Zellüberwachung \1 (ASIC): Ausgleichsschalter"),
    (re.compile(r"^ASIC(\d) capacitor$"), r"Zellüberwachung \1 (ASIC): Kondensator"),
    (re.compile(r"^ASIC(\d) common cir diag func$"), r"Zellüberwachung \1 (ASIC): Schaltkreis-Selbsttest"),
    (re.compile(r"^ASIC(\d) common cir$"), r"Zellüberwachung \1 (ASIC): Schaltkreis"),
    (re.compile(r"^ASIC(\d) open$"), r"Zellüberwachung \1 (ASIC): Unterbrechung"),
    (re.compile(r"^ASIC(\d) register$"), r"Zellüberwachung \1 (ASIC): Register"),
    (re.compile(r"^ASIC(\d) short$"), r"Zellüberwachung \1 (ASIC): Kurzschluss"),
    (re.compile(r"^ASIC(\d) shutdown$"), r"Zellüberwachung \1 (ASIC): Abschaltung"),
    (re.compile(r"^CAN comm error (.+)$"), r"CAN-Kommunikation gestört: \1"),
    (re.compile(r"^DLC diagnosis (.+)$"), r"Diagnosestecker-Kommunikation: \1"),
)

TITLES_DE: dict[str, str] = {
    "14 volt power supply": "12-V-Versorgung",
    "14 volt power voltage": "12-V-Bordnetzspannung",
    "A/C auto amp.": "Klimasteuergerät",
    "A/C system": "Klimaanlage",
    "A/C unit case temperature sensor": "Temperatursensor Klimagehäuse",
    "ABS actuator and electric unit (control unit)": "ABS-Hydraulik und Steuergerät",
    "ABS actuator and electric unit (control unit) communication": "ABS-Steuergerät Kommunikation",
    "ABS motor, motor relay system": "ABS-Pumpenmotor und Relais",
    "APP sensor": "Fahrpedalsensor",
    "ASCD SW": "Tempomat-Schalter",
    "ASCD vehicle speed sensor": "Tempomat Geschwindigkeitssignal",
    "ASIC comm IC diag func": "Zellüberwachung: Kommunikations-IC Selbsttest",
    "ASIC comm IC-R diag func": "Zellüberwachung: Kommunikations-IC (R) Selbsttest",
    "ASIC communication": "Zellüberwachung: Kommunikation",
    "AV communication": "Navi/AV-Kommunikation",
    "AV set information": "Navi/AV-Einstellungsdaten",
    "Acc relay circuit": "Zubehör-Relais (ACC)",
    "Accelerator pedal position sensor D": "Fahrpedalsensor D",
    "Accelerator pedal position sensor E": "Fahrpedalsensor E",
    "Actuator relay system": "Stellglied-Relais",
    "Air mix door motor": "Stellmotor Temperaturklappe",
    "Ambient air temperature sensor": "Außentemperatursensor",
    "Ambient sensor": "Außentemperatursensor",
    "Anti-scanning": "Wegfahrsperre: Schutz gegen Abtasten",
    "BCM": "Bordnetz-Steuergerät (BCM)",
    "Back up voltage": "Pufferspannung",
    "Batt gradual capa loss diag": "Akku: schleichender Kapazitätsverlust",
    "Batt heater control system": "Akkuheizung: Steuerung",
    "Batt pack over temp": "Akku überhitzt",
    "Batt voltage isolation sen": "Akku: Isolationsmessung",
    "Battery current sensor": "Akku-Stromsensor",
    "Battery energy cont module": "Akku-Steuergerät (LBC)",
    "Battery heater relay": "Relais Akkuheizung",
    "Battery parallel diagnosis": "Akku: Parallelprüfung",
    "Battery power supply": "Akku-Stromversorgung",
    "Battery temperature sensor": "Akku-Temperatursensor",
    "Battery voltage": "Batteriespannung",
    "Brake control system": "Bremssteuerung",
    "Brake fluid level switch": "Bremsflüssigkeitsstand",
    "Brake pedal position switch": "Bremspedalschalter",
    "Brake power supply backup unit": "Notstromversorgung Bremse",
    "Brake power supply backup unit communication": "Notstromversorgung Bremse: Kommunikation",
    "Brake switch A": "Bremsschalter A",
    "CAN comm circuit": "CAN-Kommunikation gestört",
    "CAN comm error": "CAN-Kommunikation gestört",
    "CAN communication circuit": "CAN-Kommunikation gestört",
    "CAN communication error": "CAN-Kommunikation gestört",
    "CAN error": "CAN-Fehler",
    "CPU UART": "Prozessor-Datenleitung",
    "CV system": "Ventilsystem (CV)",
    "Car crash detection": "Unfallerkennung",
    "Cell voltage deviation diag": "Zellspannungen weichen ab",
    "Chain of ECM-IMMU": "Wegfahrsperre: Verbindung Motorsteuerung",
    "Chain of VCM-IMMU": "Wegfahrsperre: Verbindung VCM",
    "Charge off error": "Ladeende-Fehler",
    "Charge relay": "Laderelais",
    "Charging connector lock rly": "Relais Ladestecker-Verriegelung",
    "Collision detection": "Kollisionserkennung",
    "Combination meter": "Kombiinstrument",
    "Communication error": "Kommunikationsfehler",
    "Compressor discharge refrigerant temperature sensor": "Kältemitteltemperatur Kompressor-Ausgang",
    "Compressor suction refrigerant temperature sensor": "Kältemitteltemperatur Kompressor-Eingang",
    "Control module": "Steuergerät",
    "Control unit (CAN)": "Steuergerät (CAN)",
    "Crash zone sensor": "Crashsensor vorne",
    "Current sensor 1": "Stromsensor 1",
    "Current sensor 1, 2 short": "Stromsensor 1 und 2 Kurzschluss",
    "Current sensor 2": "Stromsensor 2",
    "Current sensor power supply": "Stromsensor Versorgung",
    "D-motor A phase U current sen": "Antriebsmotor Phase U Stromsensor",
    "D-motor A phase U current sen 2": "Antriebsmotor Phase U Stromsensor 2",
    "D-motor A phase V current sen": "Antriebsmotor Phase V Stromsensor",
    "D-motor A phase V current sen 2": "Antriebsmotor Phase V Stromsensor 2",
    "D-motor A torque delivered": "Antriebsmotor Drehmoment",
    "DC/DC converter": "DC/DC-Wandler (12-V-Ladung)",
    "Dongle unit": "Wegfahrsperren-Modul",
    "Door satellite sensor": "Türsensor Seitenaufprall",
    "Drive motor A control module": "Motorsteuergerät",
    "Drive motor A inverter": "Inverter",
    "Drive motor A inverter IGBT": "Inverter-Leistungsstufe (IGBT)",
    "Drive motor A inverter crnt cont": "Inverter Stromregelung",
    "Drive motor A inverter over temperature": "Inverter überhitzt",
    "Drive motor A inverter voltage": "Inverter-Spannung",
    "Drive motor A over speed": "Motor-Überdrehzahl",
    "Drive motor A over temperature": "Antriebsmotor überhitzt",
    "Drive motor A position": "Motor-Rotorlage",
    "Drive motor A position sensor": "Motor-Rotorlagesensor",
    "Drive motor A temp sensor": "Motortemperatursensor",
    "Drive motor inverter temperature sensor A": "Inverter-Temperatursensor",
    "Driver air bag module": "Fahrerairbag",
    "ECU activation error": "Steuergerät startet nicht",
    "EEPROM": "Speicher (EEPROM)",
    "EPS control unit": "Servolenkung Steuergerät",
    "EPS motor": "Servolenkung Motor",
    "EV system": "Elektroantrieb",
    "EVSE": "Ladestation (EVSE)",
    "Electric compressor": "Elektrischer Klimakompressor",
    "Electric shift power supply relay": "Wählhebel Versorgungsrelais",
    "Electric shift system": "Elektrischer Wählhebel",
    "Electrically-driven intelligent brake communication": "Elektrische Bremse: Kommunikation",
    "Electrically-driven intelligent brake system": "Elektrische Bremse (ECB)",
    "Encoder error": "Drehgeber-Fehler",
    "F/S chg relay": "Relais Ladesicherung",
    "F/S relay": "Sicherheitsrelais",
    "Front door satellite sensor LH": "Türsensor vorne links",
    "Front door satellite sensor RH": "Türsensor vorne rechts",
    "Front left ABS in valve system": "ABS-Einlassventil vorne links",
    "Front left ABS out valve system": "ABS-Auslassventil vorne links",
    "Front left wheel sensor 1": "Raddrehzahlsensor vorne links",
    "Front left wheel sensor 2": "Raddrehzahlsensor vorne links (2)",
    "Front passenger air bag off indicator": "Anzeige Beifahrerairbag aus",
    "Front passenger air bag on indicator": "Anzeige Beifahrerairbag an",
    "Front right ABS in valve system": "ABS-Einlassventil vorne rechts",
    "Front right ABS out valve system": "ABS-Auslassventil vorne rechts",
    "Front right wheel sensor 1": "Raddrehzahlsensor vorne rechts",
    "Front right wheel sensor 2": "Raddrehzahlsensor vorne rechts (2)",
    "Front seat belt force limiter": "Gurtkraftbegrenzer vorne",
    "Front side air bag satellite sensor LH": "Seitenairbag-Sensor vorne links",
    "Front side air bag satellite sensor RH": "Seitenairbag-Sensor vorne rechts",
    "G sensor": "Beschleunigungssensor",
    "G sensor/yaw rate sensor": "Beschleunigungs-/Drehratensensor",
    "GPS antenna": "GPS-Antenne",
    "HEV system": "Hybrid-/EV-System",
    "HV C/U CAN comm": "Hochvolt-Steuergerät CAN",
    "HV battery negative contactor": "Hochvolt-Schütz Minus",
    "HV battery positive contactor": "Hochvolt-Schütz Plus",
    "HV battery voltage system isolation": "Hochvolt-Isolation",
    "HV system interlock diag func": "Hochvolt-Sicherheitskreis Selbsttest",
    "HV system interlock error": "Hochvolt-Sicherheitskreis offen",
    "Heat pump control unit": "Wärmepumpe Steuergerät",
    "High voltage battery main relay": "Hochvolt-Hauptrelais",
    "High voltage battery main relay +": "Hochvolt-Hauptrelais Plus",
    "High voltage battery main relay -": "Hochvolt-Hauptrelais Minus",
    "High voltage battery system": "Hochvolt-Akku",
    "High voltage circuit": "Hochvolt-Stromkreis",
    "High voltage system interlock error": "Hochvolt-Sicherheitskreis offen",
    "ICC command value": "Abstandstempomat Sollwert",
    "ID discord, IMMU-ECM": "Wegfahrsperre: Kennung passt nicht (Motorsteuerung)",
    "ID discord, IMMU-VCM": "Wegfahrsperre: Kennung passt nicht (VCM)",
    "Ign voltage": "Zündungsspannung",
    "Ignition relay": "Zündungsrelais",
    "Ignition relay circuit": "Zündungsrelais Stromkreis",
    "Ignition relay off stuck": "Zündungsrelais schaltet nicht ein",
    "Ignition relay on stuck": "Zündungsrelais klebt",
    "Ignition switch": "Start-Knopf",
    "Illumination control switch": "Helligkeitsregler Beleuchtung",
    "In-vehicle sensor": "Innenraumtemperatursensor",
    "Incomplete steering angle sensor adjustment": "Lenkwinkelsensor nicht kalibriert",
    "Incomplete stroke sensor": "Pedalwegsensor nicht kalibriert",
    "Inside antenna": "Innenantenne (Schlüssel)",
    "Intake door motor": "Stellmotor Umluftklappe",
    "Intake sensor": "Verdampfer-Temperatursensor",
    "Integrated control system": "Integrierte Steuerung",
    "Invalid battery": "Akku nicht erkannt",
    "Inverter condenser": "Inverter-Kondensator",
    "Inverter discharge error": "Inverter entlädt nicht",
    "Key registration": "Schlüssel-Anlernung",
    "Lock mode": "Sperrmodus",
    "Low voltage": "Unterspannung",
    "M/C relay": "Motorrelais",
    "Microphone": "Mikrofon",
    "Mode door motor": "Stellmotor Luftverteilung",
    "Motor": "Motor",
    "Motor A": "Antriebsmotor",
    "Motor coolant temp sensor": "Kühlmitteltemperatur Motor",
    "Motor speed": "Motordrehzahl",
    "Motor system": "Antriebssystem",
    "N/CHG port engagement error": "Normalladebuchse: Stecker nicht erkannt",
    "NATS antenna amp.": "Wegfahrsperren-Antenne",
    "Occupant classification system control unit": "Sitzbelegungserkennung",
    "Outside antenna": "Außenantenne (Schlüssel)",
    "P position switch": "Schalter Parkstellung",
    "PD module system": "Leistungsverteilung (PDM)",
    "PDM (power delivery module)": "Leistungsverteilung (PDM)",
    "PTC heater": "Elektrische Heizung (PTC)",
    "PTC heater outlet air temperature sensor": "Heizung Ausblastemperatur",
    "Parking actuator function": "Parksperre",
    "Parking actuator relay A": "Parksperre Relais",
    "Passenger air bag module": "Beifahrerairbag",
    "Power and ground system": "Stromversorgung und Masse",
    "Power switch": "Start-Knopf",
    "Pre-charge relay": "Vorladerelais",
    "Press sensor": "Drucksensor",
    "Pressure sensor": "Drucksensor",
    "Quick charge activation signal error": "Schnellladen: Startsignal",
    "Quick charge isolation signal error": "Schnellladen: Isolationssignal",
    "Quick charge permit signal error": "Schnellladen: Freigabesignal",
    "Quick charge port temp": "Schnellladebuchse Temperatur",
    "Quick charge relay": "Schnellladerelais",
    "Quick charge relay +": "Schnellladerelais Plus",
    "Quick charge relay -": "Schnellladerelais Minus",
    "Quick charge voltage sensor": "Schnellladen Spannungssensor",
    "Quick charger comm": "Schnellladesäule Kommunikation",
    "Ready off error": "Ausschalten gestört",
    "Ready signal circuit": "READY-Signal",
    "Rear left ABS in valve system": "ABS-Einlassventil hinten links",
    "Rear left ABS out valve system": "ABS-Auslassventil hinten links",
    "Rear left wheel sensor 1": "Raddrehzahlsensor hinten links",
    "Rear left wheel sensor 2": "Raddrehzahlsensor hinten links (2)",
    "Rear right ABS in valve system": "ABS-Einlassventil hinten rechts",
    "Rear right ABS out valve system": "ABS-Auslassventil hinten rechts",
    "Rear right wheel sensor 1": "Raddrehzahlsensor hinten rechts",
    "Rear right wheel sensor 2": "Raddrehzahlsensor hinten rechts (2)",
    "Refrigerant channel switching 2 way type valve": "Kältemittel-Umschaltventil (2-Wege)",
    "Refrigerant channel switching 3 way type valve": "Kältemittel-Umschaltventil (3-Wege)",
    "Refrigerant pressure sensor": "Kältemittel-Drucksensor",
    "Restart error": "Neustart-Fehler",
    "Restart inhibition": "Neustart gesperrt",
    "SOS switch": "SOS-Taste",
    "SV system": "Ventilsystem (SV)",
    "Seat belt buckle switch LH": "Gurtschloss links",
    "Seat belt buckle switch RH": "Gurtschloss rechts",
    "Seat belt pre-tensioner LH": "Gurtstraffer links",
    "Seat belt pre-tensioner RH": "Gurtstraffer rechts",
    "Sensor temp difference": "Temperatursensoren weichen ab",
    "Shift error": "Schaltfehler",
    "Shift position": "Wählhebelstellung",
    "Shift power supply": "Wählhebel Versorgung",
    "Shift signal off": "Wählhebelsignal fehlt",
    "Side airbag module LH": "Seitenairbag links",
    "Side airbag module RH": "Seitenairbag rechts",
    "Side curtain air bag module LH": "Kopfairbag links",
    "Side curtain air bag module RH": "Kopfairbag rechts",
    "Slight collision detection": "Leichte Kollision erkannt",
    "Starter relay": "Startrelais",
    "Steering angle sensor": "Lenkwinkelsensor",
    "Steering switch": "Lenkradtasten",
    "Stop lamp": "Bremslicht",
    "Stop lamp SW2": "Bremslichtschalter 2",
    "Stop lamp switch": "Bremslichtschalter",
    "Stroke sensor": "Pedalwegsensor",
    "Stuck in shift": "Wählhebel hängt",
    "Sub-CPU": "Zweitprozessor",
    "Sunload sensor": "Sonnensensor",
    "System shutoff timeout": "Abschaltung dauert zu lange",
    "TCU": "Telematik (TCU)",
    "Tel antenna": "Mobilfunkantenne",
    "Telematics switch": "Telematik-Taste",
    "Temperature sensor 1": "Temperatursensor 1",
    "Temperature sensor 2": "Temperatursensor 2",
    "Temperature sensor 4": "Temperatursensor 4",
    "Torque sensor": "Lenkmomentsensor",
    "Transmission range sensor A": "Fahrstufensensor",
    "Trip/reset switch": "Trip-/Reset-Taste",
    "VCM": "Fahrzeugsteuerung (VCM)",
    "VCM power supply": "Fahrzeugsteuerung Versorgung",
    "VCM system": "Fahrzeugsteuerung",
    "VDC system": "ESP-System",
    "VSP control unit": "Fußgänger-Warnton Steuergerät",
    "Valve coil system": "Ventilspulen",
    "Variant coding": "Variantencodierung",
    "Vehicle speed": "Fahrzeuggeschwindigkeit",
    "Vehicle speed signal": "Geschwindigkeitssignal",
    "Vehicle type": "Fahrzeugtyp",
    "Water pump 1": "Wasserpumpe 1",
    "Wheel sensor": "Raddrehzahlsensor",
    "Yaw rate sensor": "Drehratensensor",
    "Yaw rate/side/decel G sensor": "Drehraten-/Beschleunigungssensor",
}

_CODE_GROUP = {
    "P": "Antrieb/Hochvolt",
    "C": "Fahrwerk/Bremse",
    "B": "Karosserie/Komfort",
    "U": "Kommunikation",
}

_FALLBACK = {
    "P": "Fehler Antrieb/Hochvolt",
    "C": "Fehler Fahrwerk/Bremse",
    "B": "Fehler Karosserie/Komfort",
    "U": "Kommunikationsfehler",
}

# Units whose faults touch driving safety or the high-voltage system.
_CRITICAL_UNITS = {"vcm", "lbc", "inverter", "charger", "abs", "brake", "eps", "airbag"}
_COMFORT_UNITS = {"meter", "hvac", "tcu", "av", "vsp", "bcm", "ipdm"}

# Words in the English title that always mean "workshop" when stored or active.
_SERIOUS = re.compile(
    r"isolation|contactor|main relay|interlock|over temp|over discharge|over voltage|"
    r"deviation|air ?bag|pre-tensioner|crash|discharge error|brake fluid|IGBT",
    re.IGNORECASE,
)

_HINTS = {
    "kommunikation": (
        "Kommunikationsfehler. Entsteht oft, wenn die 12-V-Batterie schwach war, "
        "abgeklemmt wurde oder ein Steuergerät beim Abfragen schlief."
    ),
    "komfort": "Betrifft Komfort oder Anzeige, nicht das Fahren.",
    "hochvolt": "Betrifft Hochvolt-Akku, Antrieb oder Laden.",
    "sicherheit": "Betrifft Bremse, Lenkung oder Airbag.",
    "gespeichert": "Nur gespeichert, im Moment nicht aktiv.",
    "aktiv": "Im Moment aktiv.",
    "vorlaeufig": "Vorläufig, noch nicht bestätigt.",
}


def german_title(title: str | None) -> str | None:
    """English service-manual title -> German, None if unknown."""
    if not title:
        return None
    if title in TITLES_DE:
        return TITLES_DE[title]
    for pattern, repl in _PATTERNS:
        if pattern.match(title):
            return pattern.sub(repl, title)
    return None


def assess(entry: dict[str, Any], unit: str | None) -> tuple[str, str]:
    """(bewertung, hinweis) for one fault-code entry."""
    code = str(entry.get("code", ""))
    group = code[:1]
    active = bool(entry.get("aktiv"))
    pending_only = bool(entry.get("vorlaeufig")) and not entry.get("bestaetigt") and not active
    serious = bool(_SERIOUS.search(entry.get("titel") or "")) or code[:5] in {"P0AA1", "P0AA4", "P0AA6"}

    if group == "U":
        level = BEOBACHTEN if active else HARMLOS
        hints = ["kommunikation"]
    elif serious:
        level = WERKSTATT
        hints = ["sicherheit" if unit in {"abs", "brake", "eps", "airbag"} else "hochvolt"]
    elif unit in _CRITICAL_UNITS:
        level = WERKSTATT if active else BEOBACHTEN
        hints = ["sicherheit" if unit in {"abs", "brake", "eps", "airbag"} else "hochvolt"]
    elif unit in _COMFORT_UNITS or group == "B":
        level = BEOBACHTEN if active else HARMLOS
        hints = ["komfort"]
    else:
        level = BEOBACHTEN
        hints = []
    if pending_only and level == WERKSTATT and not serious:
        level = BEOBACHTEN
    hints.append("aktiv" if active else "vorlaeufig" if pending_only else "gespeichert")
    text = " ".join(_HINTS[h] for h in hints)
    if level == WERKSTATT:
        text += " Bitte in der Werkstatt prüfen lassen."
    elif level == BEOBACHTEN:
        text += " Beobachten, ob er wiederkommt."
    return level, text


def enrich(entry: dict[str, Any], unit: str | None) -> dict[str, Any]:
    """Add German title, group and assessment (in place, also for stored scans)."""
    de = german_title(entry.get("titel"))
    if de:
        entry["titel_de"] = de
        if not entry.get("text") or entry.get("text") == entry.get("titel"):
            entry["text"] = de
    elif "text" not in entry:
        entry["text"] = _FALLBACK.get(str(entry.get("code", " "))[:1], "Fehlercode ohne Beschreibung")
    entry["bereich"] = _CODE_GROUP.get(str(entry.get("code", " "))[:1], "unbekannt")
    entry["bewertung"], entry["hinweis"] = assess(entry, unit)
    return entry


def worst(codes: list[dict[str, Any]]) -> str | None:
    """Most serious assessment of a list of codes, None for no codes."""
    found = [c.get("bewertung") for c in codes if c.get("bewertung") in LEVELS]
    return max(found, key=LEVELS.index) if found else None
