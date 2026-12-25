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

* `leaf_vlinker_fahrt`: start, ende, dauer_min, km, kwh, kwh_100km, soc_start, soc_ende, km_stand; `ersetzt` (ab 0.7.3): Ende der vorher gemeldeten Teilfahrt, die dieses Ereignis ersetzt
* `leaf_vlinker_ladung`: start, ende, dauer_min, kwh_akku, soc_start, soc_ende, typ, max_kw, max_temp, km_stand
* `leaf_vlinker_reifen` (ab 0.6.0): rad, druck_20c_bar, abweichung_zu_anderen_bar, veraenderung_bar, bar_je_30_tage, befund

Eine Fahrt beginnt, wenn das Auto „an“ meldet, und endet beim Abschalten oder bei Ladebeginn.
Kommen unterwegs 5 Minuten lang keine Datensätze des Loggers (z. B. Hotspot weg), wird die Fahrt vorläufig
gemeldet. Schickt der Logger den Rest später nach, läuft sie weiter und das nächste Ereignis ersetzt das erste.

Werte bleiben stehen, während der Leaf schläft (auch über HA-Neustarts).
Der SOH-Verlauf wird einmal pro Tag gespeichert; der Jahrestrend erscheint nach
mindestens 30 Tagen und 5 Messtagen.

Hinweis: „Gids“ sendet der Leaf nur als Rundsendung auf dem EV-CAN, der über die
OBD-Buchse mit einem normalen ELM327 nicht erreichbar ist. Ersatz: Energie
verfügbar (kWh, geschätzt aus Ah × SOC × Nennspannung).

## Komplett-Auslesung und Fehlercodes (ab 0.3.0)

Beim ersten Verbinden und danach höchstens alle 6 Stunden (oder per Knopf
„Komplett auslesen“, nur wenn der Leaf ohnehin wach ist) fragt die Integration
alle bekannten Steuergeräte ab: VCM, Akku (LBC), Inverter, Ladegerät, BCM,
Kombiinstrument, Klima, ABS, Bremse, Lenkung, Airbag, IPDM, TCU, Navi, VSP.

- Fehlerspeicher **nur lesen** (UDS 19 02, Rückfall KWP2000 18 02). Es wird nie
  etwas gelöscht und keine Diagnosesitzung geöffnet.
- Kennungen (Teilenummer/Software, falls das Steuergerät sie herausgibt) und
  Fahrgestellnummer.
- Sensor „Fehlercodes“ (Anzahl, Liste je Steuergerät), Binärsensor „Fehlercode
  gespeichert“, Event `leaf_vlinker_fehlercodes` bei neuen Codes.

Zusätzliche Live-Werte aus der VCM: Fahrstufe, Geschwindigkeit, Motorleistung,
Drehzahl, Nebenverbraucher, Klimaleistung, PTC-Heizung/Kompressor geschätzt,
12-V-Spannung, Klima an, Heckscheibenheizung, Eco, e-Pedal.

## Nachlauf nach dem Abstellen (ab 0.4.1)

Wer zu Hause ankommt und das Auto sofort ausschaltet, verpasst das Fenster über 13,2 V. Deshalb wird nach dem Abstellen
(oder wenn das Fahrzeug wieder in Bluetooth-Reichweite kommt) **5 Minuten lang einmal** komplett ausgelesen, aber nur,
solange der 12-V-Strom (`sensor.leaf_12v_strom`, Option `gate_current_entity`) zeigt, dass der Leaf von selbst noch wach ist
(≤ −0,1 A). Ein schlafender Leaf (0 A) wird nie angesprochen. Lag die letzte Abfrage weniger als 2 Minuten zurück, entfällt der Nachlauf.

## ESP32-Logger statt vLinker (ab 0.4.0)

`esphome/leaf-obd.yaml` + Komponente `esphome/components/leaf_obd`: ein LilyGO
T-CAN485 (ESP32 mit CAN) direkt am OBD-Stecker. Strom über **Pin 8** (nur bei
eingeschaltetem Auto, über 12→5-V-Wandler und Sicherung), CAN an Pin 6/14, Masse
Pin 4/5, Echtzeituhr DS3231 an GPIO32/33.

- Fragt dieselben Werte ab wie der vLinker (nur lesende Dienste 21/22/19/18).
- Speichert jeden Zyklus auf der microSD-Karte (max. 32 GB, FAT32), ohne Karte in einem
  256-kB-Ringpuffer im Flash.
- Zu Hause schickt er alles als Event `esphome.leaf_obd_record` an HA; die
  Integration wertet die Datensätze mit ihrem Zeitstempel aus (Fahrten, Ladungen,
  Akku-Gesundheit, Fehlercodes). Kein MQTT-Passwort nötig.
- Ab 0.7.0 bestätigt die Integration jeden Datensatz über die ESPHome-Aktion `record_ack`. Erst
  dann gilt er als gesendet, sonst schickt der Logger ihn erneut. **Deshalb zuerst die Integration
  auf 0.7.0 bringen, dann den Logger aufspielen.**
- In ESPHome beim Gerät „Darf Home-Assistant-Aktionen ausführen“ ist nicht nötig
  (Events mit Präfix `esphome.` sind erlaubt).

## Neu in 0.5.0: alles, was sich auslesen oder berechnen lässt

Wichtige Werte stehen unter „Sensoren“, technische unter „Diagnose“.

| Gruppe | Neu |
|---|---|
| Akku | Strom jetzt aus dem genaueren zweiten Stromwert des BMS (der erste liest beim Laden 15–35 % zu hoch; beide und der VCM-Strom als Attribut), 12-V-Spannung vom BMS (1 mV statt 80 mV), Min/Max-Zelle bei jeder Abfrage (21 03) |
| Tacho | Ladestand wie im Tacho (mit Abstand zum BMS-Wert), Reichweite wie im Tacho |
| Gesundheit | SOH ungefiltert + Kapazität aus dem Gesundheitsblock (Attribute), Balken direkt vom BMS, Isolationswert (roh) + „Isolation auffällig“ (fällt unter 60 % des eigenen Mittels), Ladungen auf 100 %, Schildkröten-Modus (Anzahl) und Lebenslauf-Histogramme (Temperatur/Ladestand bei Fahrt- und Ladebeginn), Seriennummer + Teilenummer des Akkus, BMS-Zähler 21 0C |
| Berechnet | Ladeverluste je Ladung (Wallbox-kWh gegen kWh in den Akku), Ladewirkungsgrad live, gemessene Kapazität (Energie je % Ladestand), Vollzyklen, SOH-Verlust je 10.000 km, GIDs, eigene Reichweite aus dem Verbrauch der letzten Strecken, „Voll geladen um“ |
| Fahrt (nur im READY) | Innenraum-, Verdampfer-, Motortemperatur, Kompressordrehzahl, Gebläse, Drehmoment (Ist/Soll/Inverter), Fahrpedal, Lenkwinkel, Bremsdruck (roh), Raddrehzahlen, Lichtschalter/Wischer/Blinker (Zuordnung unbestätigt) |
| Fahrten (ESP-Logger) | Energie fürs Fahren, Rekuperation, Klima, Nebenverbraucher, Spitzenleistung, niedrigste Spannung; Reifendruck während der Fahrt |
| Fehlercodes | Klartext-Titel für 539 Codes aus dem Nissan-Werkstatthandbuch 2019 (englisch, je Steuergerät) |
| CAN-Broadcasts (ESP) | Der Logger hört passiv mit und meldet alle CAN-IDs; erscheinen 0x5BC/0x1DC/0x55B/0x1DB, werden echte GIDs, Leistungsgrenzen, Ladestand und Strom ausgewertet |

Ladeverluste und Wirkungsgrad nutzen die evcc-Sensoren der Wallbox (in den Optionen wählbar) und
werden nur berechnet, wenn der Leaf selbst „AC (Wallbox)“ meldet. Alle Rechenwerte sind
Schätzungen und als solche beschriftet.

## Neu in 0.6.0: Auswertungen mit dem ESP-Logger

| Entität | Was sie zeigt |
|---|---|
| Zu Hause (device_tracker) | Sofort „zu Hause“, sobald der ESP-Logger im WLAN ist, der Batteriewächter sendet oder der vLinker gehört wird. „Weg“, wenn der Logger „Fährt“ gemeldet hat und dann das WLAN verlässt. Bluetooth-Funkstille allein zählt nicht (der Batteriewächter fällt im Stand oft stundenlang aus). |
| Reifen verliert Luft | Je Fahrt Mittelwert jedes Rads, auf 20 °C umgerechnet, und Vergleich mit den anderen drei Rädern. Warnung bei 0,15 bar Verlust gegenüber früher, bei mehr als 0,12 bar je 30 Tage oder unter 2,0 bar. Ab 3 Fahrten. |
| Schnellladungen | Liste der letzten DC-Ladungen mit Dauer, kWh, mittlerer und höchster Leistung, kW bei 30/50/70 %, Temperaturanstieg und Kurve der letzten Ladung. Während DC fragt der Logger alle 15 s. |
| Verbrauch nach Bedingungen | km-gewichteter Verbrauch nach Außentemperatur und Durchschnittsgeschwindigkeit, Anteil Heizung/Klima |
| Reichweite im Winter | Nutzbare Energie einer vollen Ladung durch den Verbrauch bei unter 5 °C (oder hochgerechnet auf 0 °C) |
| Zellspreizung unter Last / Schwache Zellen unter Last | Der Logger liest bei mehr als 120 A Entladung sofort alle 96 Zellen. Verglichen mit den Zellen in Ruhe ergibt das den Mehrwiderstand jeder Zelle; auffällig ab 0,3 mΩ über dem Durchschnitt nach 5 Messungen. Die Lastmessungen fließen nicht in die normale Zellstatistik ein. |

## Neu in 0.7.0: Hotspot, SD-Karte, Kosten, Fahrstil, Klartext-Fehlercodes

| Entität | Was sie zeigt |
|---|---|
| Letzte Fahrt Fahrstil | sanft, normal oder sportlich, aus Rekuperationsanteil, starken Beschleunigungen und Bremsungen je 10 km (nur ESP-Logger) |
| Letzte Fahrt Kosten / Ladekosten diesen Monat | Aus den kWh und dem Strompreis der Ladungen, mit Kosten je 100 km und den letzten Monaten als Attribut |
| Reichweite heute (Wetter) | Ladestand im Tacho durch den Verbrauch, der bei der heutigen Vorhersage zu erwarten ist |
| Schnellladung Prognose | Erwartete Ladeleistung bei der jetzigen Akkutemperatur |
| Akku-Lebensdauer bis 70 % | Kilometerstand (und mit genug Verlauf das Jahr), bei dem 70 % SOH erreicht werden. Linear gerechnet, also nur ein Richtwert. |
| 12-V-Batterie (Logger) | Spannung, Strom und Ladestand vom Victron SmartShunt, vom Logger im Auto mitgehört |
| Fehlercodes | Deutscher Text, Einschätzung und eine Zusammenfassung für die Werkstatt |

**ESP-Logger**

- **Live unterwegs:** Mit dem Handy-Hotspot (`hotspot_ssid`, 2,4 GHz) schickt er jeden Datensatz per HTTPS an einen
  HA-Webhook. Im Heim-WLAN (`home_ssid`) läuft alles über die API.
- **Victron:** liest die „Instant Readout“-Pakete selbst, spricht dafür direkt mit dem Bluetooth-Controller und
  verbindet sich nie. `esp32_ble` und `esp32_ble_tracker` dürfen deshalb nicht zusätzlich in der YAML stehen, und
  `power_save_mode: none` ist mit Bluetooth nicht möglich.
- **Speicher:** drei Diagnosewerte (frei, größter Block, Tiefstwert) zeigen, ob es eng wird.

**Akku-Zertifikat:** `dashboard/leaf-zertifikat-card.js` als Dashboard-Ressource (Modul) eintragen und die Karte
`custom:leaf-zertifikat-card` einfügen. Sie zeigt eine A4-Seite mit allen Akku-Werten zum Drucken oder als PDF. Private
Auswertung, kein Gutachten.

Behoben: Fahrten ohne lückenlose Messung brachen in 0.6.0 beim Abschluss mit einem Fehler ab. Platzhalter des Autos
(Motordrehzahl 16383, SOH ungefiltert 1,44 %) werden nicht mehr als Werte angezeigt.

### Quellen und Lizenzen

Byte-Positionen: canair (philipkocanda/canair, MIT), OBDb Nissan-Leaf, Battery-Emulator
(dalathegreat), dalathegreat/leaf_can_bus_messages, OVMS, LeafDash. Die Fehlercode-Titel in
`dtc_titles.py` stammen aus dem canair-Profil (MIT License, Copyright (c) 2025-2026 The canair
contributors).

## Neu in 0.8.0: Routenplaner mit Ladeplanung (Leaf + MG4)

Ein zweiter Eintrag der Integration („Routenplaner (Leaf + MG4) einrichten“ beim Hinzufügen)
plant Fahrten mit Ladestopps – wie A Better Routeplanner, aber direkt in HA mit den echten
Akkuwerten.

**Planung vor der Fahrt**
* Route über OpenStreetMap (OSRM), Zwischenziele, Autobahn/Maut/Fähre meiden, Abfahrtszeit.
* Verbrauch je Kilometer aus Physik: Tempo (Reisetempo Autobahn einstellbar), Steigungen
  (Höhenprofil Open-Meteo), Wetter zur Durchfahrtszeit (Temperatur, Gegenwind, Regen),
  Heizung/Wärmepumpe, Zuladung, kalter Akku. Verbrauchsfaktor lernt aus jeder Fahrt.
* Ladesäulen: eigene lokale Liste aller Schnelllader aus OpenStreetMap für Deutschland und die
  Nachbarländer (DE, AT, CH, NL, BE, LU, DK, CZ), im Hintergrund geladen und wöchentlich
  erneuert – die Planung hängt so nicht an den oft überlasteten Overpass-Servern. Außerhalb
  davon Live-Abfrage. Ergänzt durch die Open ChargePoint DataBase (OCPDB, Ladesäulenregister
  + Live-Status vieler Betreiber). Leaf nur **CHAdeMO**, MG4 **CCS**, Mindestleistung,
  Betreiber bevorzugen/ausschließen, defekte Säulen fallen raus. Optional Open Charge Map.
* Optimierung der Stopps auf kürzeste Gesamtzeit (Fahren + Umweg + Laden), lädt nur so weit
  wie nötig oder mehr, wenn es an schnellen Säulen Zeit spart; „Weniger Stopps“ einstellbar.
* Ladekurven je Auto; beim Leaf mit **Rapidgate**: Akkutemperatur (Startwert vom vLinker/ESP)
  steigt beim Fahren und Laden, warme Akkus laden langsamer. Kalte Akkus ebenso.
* Ergebnis: Ankunft, Ladestand am Ziel, je Stopp Ankunfts-/Abfahrts-%, Ladezeit, kWh, Kosten,
  Akkutemperatur, Ausweich-Säulen, Apple-Karten-Link. Hinweis, mit wie viel % man ohne Stopp
  ankäme; Knopf „Bis Abfahrt zu Hause laden“ setzt den evcc-Abfahrtsplan.

**Während der Fahrt** (Aktion `leaf_vlinker.route_start`)
* Standort (MG4: SAIC, Leaf: iPhone) und Ladestand alle 30 s gegen den Plan; misst den echten
  Verbrauch und rechnet damit weiter.
* Plant automatisch neu, wenn der Ladestand nicht reicht, ein Stopp überflüssig wird, die
  Route verlassen wurde oder die nächste Säule (ab 60 km vorher alle 5 min geprüft) außer
  Betrieb oder zweimal hintereinander komplett belegt ist.
* Push mit Apple-Karten-Link: Fahrt gestartet, Ladestopp in 10 km, neue Ladeplanung,
  „genug geladen – weiterfahren“, angekommen. Live-Aktivität (Sperrbildschirm/CarPlay).
* Nach HA-Neustart läuft eine aktive Fahrt weiter.

**Bedienung**: Karte `custom:routenplaner-card` (Datei und Leaflet liefert die Integration
selbst unter `/leaf_vlinker_static/routenplaner-card.js`, als Dashboard-Ressource eintragen).
Aktionen: `route_plan`, `route_start`, `route_stop`, `route_replan`, `route_clear`,
`route_home_charge`. Sensoren des Geräts „Routenplaner“: Status (Plan als Attribut),
Ladestand bei Ankunft, Ankunft, Restkilometer, Nächster Ladestopp, Ladestand am nächsten
Stopp, Ladestopps; Knöpfe Fahrt starten/beenden, Neu planen.

Grenzen: Belegung gibt es nur für Betreiber, die sie an die Mobilithek melden; Ladezeiten und
Verbrauch sind Modellwerte, die mit jeder überwachten Fahrt genauer werden.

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
`ATFCSH`, `ATFCSD300000`, `ATFCSM1`, `ATCRA`. LBC 79B/7BB: 21 01, 21 02, 21 03,
21 04, 21 06, 21 0C, 21 61, 21 62, 21 83, 21 84. VCM 797/79A: 22 1304, 22 114E, 22 1234,
22 1183, 22 1236, 22 1203, 22 1205, 22 1128, 22 1248, 22 1254 u. a. Tacho 743: 22 0E01,
0E25–0E28, 0E2D, 0E2E. Klima 744: 21 10. Inverter 784: 22 1121, 22 1225. ABS 740:
22 1102–1105, 1115, 1208, 1209. BCM 745: 21 09. Nur lesende Dienste (21/22/19/18). Byte-Positionen nach Dala's Leaf-CAN-Tabellen und dem OVMS-Leaf-Modul.
Tests: `pytest tests/` (Decoder mit echten Mitschnitten, Wach-Logik mit Fake-Dongle).
