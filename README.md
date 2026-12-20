# Leaf Akku (vLinker)

Eigene Home-Assistant-Integration, die den Akku eines Nissan Leaf über einen
ELM327-BLE-Dongle (Vgate vLinker MC+, LeLink, Veepeak …) ausliest – dieselben
Abfragen wie LeafSpy, nur direkt in HA über den vorhandenen Bluetooth-Proxy.

## Grundsatz: Der Leaf wird nie geweckt

* Verbunden wird nur, wenn der Leaf **ohnehin wach** ist. Erkannt wird das an der
  12-V-Spannung (Victron SmartShunt, `sensor.leaf_12v_spannung`): Läuft der DC/DC-
  Wandler (Auto an oder lädt), liegt sie über 13,2 V.
* Fällt sie unter 12,9 V, wird **sofort** getrennt, ohne weitere Anfrage.
* Ist der Victron-Wert unbekannt/nicht verfügbar, wird **nicht** abgefragt.
* Zusätzlich fragt die Integration zu Beginn jedes Durchgangs das Auto selbst:
  Meldet es „aus“ und lädt nicht (z. B. Restspannung nach dem Abstellen), trennt sie
  und verbindet erst wieder, nachdem die Spannung einmal unter 12,9 V gefallen ist.
* Der Knopf „Jetzt abfragen“ hält sich an dieselben Regeln.
* Der Dongle selbst schläft, solange keine Bluetooth-Verbindung besteht.

## Werte

| Gruppe | Sensoren |
|---|---|
| Akku | Ladestand (BMS, genau), SOH (BMS, 0,01 %), Hx, Kapazität (Ah), Kapazität/Energie geschätzt (kWh), Spannung, Strom, Leistung |
| Zellen | min/max/Mittel, Differenz (alle 96 Werte als Attribut), 96 Einzelzellen (standardmäßig deaktiviert), Zellen im Balancing |
| Temperatur | Mittel/min/max (Sensoren als Attribut) |
| Laden | Ladestecker, Lademodus, Bordlader-Leistung, Zähler Schnell-/AC-Ladungen |
| Diagnose | Akku-Gesundheit (Gesamtnote + Befund), SOH aus Kapazität, Kapazitätsbalken, Zellbalance, schwache Zellen, Innenwiderstand (Schätzung), SOH-Verlust pro Jahr, Prognose SOH 70 %, Akku-Problem (binär) |
| Auto | Kilometerstand, Reifendruck (4×), Außentemperatur – direkt vom Auto, unabhängig von NissanConnect |
| Fahrten | Letzte Fahrt: Strecke, Energie aus dem Akku, kWh/100 km; Fahrt läuft |
| Laden | Letzte Ladung: kWh in den Akku, Dauer, Max-Leistung, Max-Temperatur, Ladekurve (Attribut); Ladung läuft |
| Langzeit | Auffällige Zellen (dauerhaft niedrig oder oft die schwächste), Akku heiß (≥ 40 °C) |
| Status | Status, Verbunden, Wach, Letzte Abfrage, Spannung OBD-Buchse |

### Ereignisse für Automationen

* `leaf_vlinker_fahrt`: start, ende, dauer_min, km, kwh, kwh_100km, soc_start, soc_ende, km_stand
* `leaf_vlinker_ladung`: start, ende, dauer_min, kwh_akku, soc_start, soc_ende, typ, max_kw, max_temp, km_stand

Eine Fahrt beginnt, wenn das Auto „an“ meldet, und endet beim Abschalten oder bei Ladebeginn.

Werte bleiben stehen, während der Leaf schläft (auch über HA-Neustarts).
Der SOH-Verlauf wird einmal pro Tag gespeichert; der Jahrestrend erscheint nach
mindestens 30 Tagen und 5 Messtagen.

Hinweis: „Gids“ sendet der Leaf nur als Rundsendung auf dem EV-CAN, der über die
OBD-Buchse mit einem normalen ELM327 nicht erreichbar ist. Ersatz: Energie
verfügbar (kWh, geschätzt aus Ah × SOC × Nennspannung).

## Installation

1. Ordner `custom_components/leaf_vlinker` nach `/config/custom_components/` kopieren
   (oder per Marketplace als benutzerdefiniertes Repository).
2. Home Assistant neu starten.
3. vLinker in den Leaf stecken, Auto einschalten. HA meldet den Dongle meist von
   selbst unter Einstellungen → Geräte & Dienste („Entdeckt“). Sonst „Integration
   hinzufügen“ → „Leaf Akku (vLinker)“.
4. Im zweiten Schritt den 12-V-Sensor (Victron) und die Schwellen prüfen.

Wichtig: Der Dongle darf nicht gleichzeitig mit dem iPhone (LeafSpy) verbunden sein.

## Technik

ELM327: `ATZ ATE0 ATL0 ATS0 ATH1 ATSP6 ATCAF1`, Ziel je Steuergerät mit `ATSH`,
`ATFCSH`, `ATFCSD300000`, `ATFCSM1`, `ATCRA`. LBC 79B/7BB: 21 01, 21 02, 21 04,
21 06, 21 61. VCM 797/79A: 22 1304, 22 114E, 22 1234, 22 1183, 22 1236, 22 1203,
22 1205. Byte-Positionen nach Dala's Leaf-CAN-Tabellen und dem OVMS-Leaf-Modul.
Tests: `pytest tests/` (Decoder mit echten Mitschnitten, Wach-Logik mit Fake-Dongle).
