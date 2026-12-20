# Anbindung ans Fahrtenbuch (wird nach der Installation eingerichtet)

Sobald die Entitäten existieren, richtet Claude ein:

1. **Leaf-Ansicht im Dashboard /auto-fahrtenbuch**: Karte „Akku“ mit SOH (BMS),
   Kapazität Ah, Akku-Gesundheit + Befund, Zellspreizung, SOH-Verlust pro Jahr,
   Prognose 70 %, Verlauf SOH/Ah (Statistik).
2. **Echter Fahrverbrauch für den Leaf**: Bisher kennt das Fahrtenbuch beim Leaf nur
   km und Ladestrom aus evcc. Mit `sensor.leaf_akku_energie_verfugbar_geschatzt`
   (Ah × SOC) am Fahrtbeginn und -ende lässt sich der Verbrauch je Fahrt in kWh und
   kWh/100 km eintragen (Feld `fahr_kwh` im Event `fahrtenbuch_eintrag`).
3. **Monatsbericht**: SOH und Kapazität zum Monatsende in den Bericht aufs iPhone.
4. **Push bei Akku-Problem**: `binary_sensor.leaf_akku_akku_problem` → Nachricht mit Befund.
