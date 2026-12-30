# Tarifvergleich: Octopus vs. Tibber

Vergleicht auf Viertelstundenbasis, was dein tatsächlicher Verbrauch bei Octopus (feste Tageszonen) und bei Tibber (dynamisch) gekostet hätte, inklusive Variante mit Auto-Laden in den günstigsten Nachtzeiten. Läuft als ein Docker-Container auf dem Raspi, Dashboard auf Port 8765 (anderer Host-Port: `TV_PORT=9000 docker compose up -d`; belegte Ports prüfst du mit `ss -tlnp`).

## Start

```bash
cp config/config.example.yaml config/config.yaml   # anpassen (siehe unten)
docker compose up -d --build
# Dashboard: http://<raspi>:8765
```

Zum Ausprobieren ohne echte Daten: `python -m tarifvergleich.demo /tmp/demo.db` und danach `TV_DB=/tmp/demo.db python -m tarifvergleich`.

## Was du eintragen musst

1. `tibber.token` (oder `TIBBER_TOKEN`).
2. `home_assistant.token` (Long-Lived Access Token) und `home_assistant.url`.
3. `channels`: je Kanal eine Quelle (`ha` mit Entity-ID oder `evcc` mit Pfad in `/api/state`) und eine Art (`kind`):
   `counter` (kumulativer kWh-Zähler), `session` (Zähler, der je Ladesession auf 0 springt) oder `power`
   (Momentanleistung in W/kW; wird alle 30 s abgetastet und integriert, `direction: positive|negative` trennt
   Bezug und Einspeisung eines vorzeichenbehafteten Sensors). Pflicht ist `grid_import`; `grid_export`, `ev`
   (Auto) und `dhw` (Warmwasser der WP) sind optional.
4. Grundgebühren beider Tarife und die Einspeisevergütung. Standardwert 0 beziehungsweise 8 ct, das verfälscht den Vergleich.
5. Octopus-Zonen prüfen: **0–2 Uhr ist als 28,1 ct angenommen**, weil nur 2–24 Uhr genannt waren.

## Datenfluss

| Job | Takt | Aufgabe |
|---|---|---|
| `power` | alle 30 s | tastet Leistungs-Kanäle ab und integriert sie zu kWh |
| `meters` | alle 15 min | liest Zähler, speichert die Differenz je Viertelstunde |
| `tibber` | stündlich | holt Viertelstundenpreise heute/morgen (Tibber kann nicht rückwärts) |
| `spot` | alle 3 h | Börsenpreise (Energy-Charts, DE-LU; bei Ausfall automatisch SMARD der Bundesnetzagentur) ab `start_date`, rechnet damit Tibber-Preise der Vergangenheit nach |
| `backfill` | beim Start, täglich | holt die HA-Stundenstatistik für die Zeit vor dem ersten Lauf (auf Viertelstunden verteilt) |

Kalibrierung: Tibber-Preis ≈ (1 + MwSt) × Börsenpreis + Aufschlag. Der Aufschlag (Netzentgelte, Abgaben, Marge) wird als Median aus den echten Tibber-Preisen bestimmt, sobald welche vorliegen. Der Wert steht unter „Datenstand & Jobs".

Ohne Tibber-Vertrag liefert die API keine Preise. Dann gilt `tibber.offset_ct_gross` aus der Config (Stichproben vom 28.11.2026 ergaben 15,3 ct brutto). Nachprüfen mit Preisen von der Tibber-Webseite/-App: `docker compose exec tarifvergleich python -m tarifvergleich.calib 2026-11-28 16:00=39.42 17:30=42.90`. Netzentgelte und Abgaben ändern sich meist zum Jahreswechsel – dann neu prüfen.

## Tagesansicht

Der Button **Heute** (oder `/#heute`) und jeder Einzeltag im von/bis-Feld schalten das Dashboard in die Tagesansicht: Kosten im Tagesverlauf je Viertelstunde, Preise und Netzbezug des Tages sowie die Kosten nach Verbraucher. Elemente, die nur über mehrere Tage Sinn ergeben (Tagesdifferenz, Risiko, Monate, Tagestabelle), sind dann ausgeblendet. Beim laufenden Tag sind die optimierten Szenarien erst am Abend aussagekräftig, weil sie nur in schon vergangene Viertelstunden verschieben können.

## Tab „Solar“

Enthält die Solarumlage und den **Jahresvergleich der Solarproduktion** (Monatssummen je Jahr, kumulierte Jahreskurven, Tabelle). Für Jahre vor `start_date` setzt du beim Kanal `pv_production` `history_start: "2022-01-01"` (Inbetriebnahme der Anlage); der Backfill holt dann nur für diesen Kanal die HA-Statistik ab dem Datum nach. Der Tab ist per `#solar` direkt aufrufbar.

## Zugangsdaten & Wiederherstellung

Token gehören nicht in die `config.yaml`, sondern in eine `.env` neben der `docker-compose.yml` (siehe `.env.example`, steht in `.gitignore`). Die `config.yaml` enthält dann nur Entitäten und Preise und kann ohne Geheimnisse gesichert werden. Der einzige echte Zugangswert ist der Home-Assistant-Token; geht er verloren, erzeugt man in HA einfach einen neuen. Die Datenbank in `data/` ist nicht kritisch: Verbrauch (HA-Statistik) und Börsenpreise werden beim Start per Backfill neu geholt. Verloren gehen nur Livewerte ohne HA-Historie (Heizstab-Kanäle).

## Szenarien

- **Octopus (Ist)** und **Tibber (gleicher Verbrauch)**: konservativ, ohne Verhaltensänderung.
- **Tibber optimiert**: Netz-Ladeenergie des Autos (je Viertelstunde `min(ev, netzbezug)`) wird innerhalb von `ev.shift_window` auf die günstigsten Viertelstunden gelegt, begrenzt durch `ev.max_kw`.
- **Octopus optimiert**: dieselben Verschiebungen für Octopus, damit der Vergleich fair ist.
- Mit Kanal `dhw` (Strom der WP nur für Warmwasser) wird der Warmwasser-Block als zusammenhängende Stunde in die günstigste Zeit von `dhw.window` gelegt. Bei Octopus ändert das kaum etwas, weil 12–16 Uhr ohnehin eine einheitliche günstige Zone ist.

- **Batterie-Arbitrage** (`battery:`): in beiden optimierten Szenarien lädt die Batterie je Tag zu den günstigsten Stunden aus dem Netz und speist das Haus in den teuersten Stunden. Berücksichtigt werden Kapazität, Leistungsgrenze und – standardmäßig bewusst **nicht** – Ladeverluste (`round_trip_eff: 1.0`) und Abnutzung (`wear_ct_per_kwh: 0`); beides lässt sich einstellen, realistisch wären ca. 0,90 und 3 ct/kWh. Außerdem – an Tagen mit viel Einspeisung – die schon durch PV belegte Kapazität. Bei Octopus greift der Effekt über die Zonen (21,1 ct nachts/mittags gegen 33,1 ct abends), daher wird er fair für beide gerechnet. Abschalten mit `battery.enabled: false`.
- **Kosten nach Verbraucher**: Netzbezug wird je Viertelstunde in Auto, Warmwasser, Heizung (optionaler Kanal `heating`, optional `heat_heater`) und Rest aufgeteilt und mit beiden Tarifen bewertet. PV-Eigenverbrauch ist darin nicht sichtbar, die Zuordnung erfolgt in dieser Reihenfolge.

- **Solarumlage** (Kanal `pv_production`): wie in deiner Monatstabelle – Autarkiegrad = (Erzeugung − Einspeisung) ÷ Gesamtverbrauch, Gesamtverbrauch = Netzbezug + Eigenverbrauch. Je Kategorie (Heizung, Warmwasser, Auto, Haus) ergibt Autarkiegrad × Verbrauch den Solaranteil, der Rest ist Netzbezug und wird mit dem verbrauchsgewichteten Ø-Netzpreis des Monats (Octopus bzw. Tibber) bewertet. Optional lässt sich der Solaranteil mit der Einspeisevergütung als Opportunitätswert hinzurechnen. Die Heizung wird separat ausgewiesen (WP-Heizung + Heizstab im Heizbetrieb über `heat_heater` mit `gate: {…, not_equals: "Hot Water"}`) und vom Haus abgezogen: Haus = Gesamt − Heizung − Warmwasser − Auto. Batterieverluste und Speicherstandsänderung bleiben unberücksichtigt.

Nicht enthalten: Haushaltsgeräte, Wärmepumpen-Verschiebung der Heizung, zeitvariable Netzentgelte.

## Hinweise

- Ein dynamischer Tarif setzt ein intelligentes Messsystem (iMSys) voraus.
- Energy-Charts erlaubt 2 Anfragen/Minute; der Backfill wartet entsprechend. Format der Antwort (`unix_seconds`/`price`) ist tolerant geparst; fällt Energy-Charts aus oder fehlen dort Preise bis heute, holt der Job dieselben Preise von SMARD (abschaltbar mit `spot: {fallback: ""}`). Welche Quelle zuletzt genutzt wurde, steht in der Meldung des Jobs `spot`.
- Daten liegen in `data/tarifvergleich.db` (SQLite) und lassen sich beliebig weiter auswerten.
- Tests: `python tests/test_core.py`.

## Normalertrag und Wetter (Tab Solar)

Das Panel „Solarertrag im Vergleich zum Normalwert“ zeigt je Monat, wie viel Prozent des üblichen Ertrags erreicht wurden
(Mittel derselben Tage in allen anderen Jahren, mit Min/Max-Spanne). Der laufende Monat wird nur bis gestern verglichen.
Ein Jahr zählt nur, wenn für den verglichenen Zeitraum jeder Tag Daten hat.

Die Historie kommt aus einer **CSV** (`pv_history_csv`, auch als Liste): Portal-Export „Vergleichsdiagramm Monat“ (Spalten `Messzeit`, `Energie (MWh)`)
oder Tageswerte (Datum, Wert; Trenner `;`, Tab oder `,`; Einheit über `pv_history_unit`). Datei in `./data` legen, Pfad `/data/…`.
Monate ohne Tageswerte füllt die CSV gleichmäßig auf die Tage; die SolarEdge-V1-API ist abgeschaltet und nicht mehr eingebunden.

Der Job `pvhistory` läuft alle 12 Stunden (siehe „Datenstand & Jobs“). Tageswerte aus Home Assistant haben Vorrang vor den Monatswerten der CSV.

**Wetter:** mit `location.lat`/`lon` holt der Job `weather` Tagesmitteltemperatur und Sonnenscheindauer von Open-Meteo (ERA5-Archiv plus letzte Tage).
Daraus entstehen Temperaturabweichung, Sonnenschein in % des Normalen und Heizgradtage (Gt 20/15) je Monat.

## Export nach Actual Budget

Im Tab Solar teilt das Panel „Stromrechnung nach Actual exportieren“ die Buchung der Stromrechnung in Actual per Split auf
Auto, Warmwasser, Heizung und Haus auf (Kategorienamen unter `actual.categories`). Ablauf:

1. Oben „Letzter Abrechnungsmonat“ wählen (12. bis 11., `billing_day`), Rechnungsbetrag eintragen, „Vorschau“.
2. Die App sucht in Actual die ungesplittete Ausgabe mit genau diesem Betrag (im Zeitraum bis `search_days_after` Tage nach Ende, optional nur im Konto `actual.account`).
3. Die Anteile aus der Solarumlage (Netzkosten je Verbraucher, das Haus trägt Grundgebühr minus Einspeisung) werden auf den Rechnungsbetrag skaliert, Rundungsreste gehen ins Haus.
4. „In Actual buchen“ macht aus der Buchung einen Split. Es wird nichts gelöscht; bereits gesplittete Buchungen werden übergangen.

Konfiguration: `actual.url`, `actual.budget` (Name oder Sync-ID) in der `config.yaml`, `ACTUAL_PASSWORD` (und ggf. `ACTUAL_ENCRYPTION_PASSWORD`) in der `.env`.
Die Kategorien müssen in Actual existieren. Zugriff über die Python-Bibliothek `actualpy`.

## Umlagemodelle und Heizenergie aus PV

Im Tab Solar und bei „Kosten nach Verbraucher“ (Tarifvergleich, mit Häkchen „Solarstrom einrechnen“) gibt es zwei Umlagemodelle:

- **Autarkiegrad** (Standard): Verbrauch je Kategorie x Autarkiegrad ist der Solaranteil, der Rest kostet den Ø-Netzpreis.
- **Überschuss-PV an Heizung + Warmwasser**: Haus und Auto nutzen die PV zuerst (tageweise gerechnet), ihr Verbrauch kostet den jeweiligen Tarifpreis, auch der PV-Anteil.
  Nur der PV-Strom, der sonst exportiert worden wäre, geht an Heizung und Warmwasser (anteilig nach Verbrauch), gratis oder (Häkchen „mit Einspeisevergütung bewerten“) zur Einspeisevergütung. Deren übriger Strom kostet den jeweiligen Preis (Octopus-Zone bzw. Tibber-Viertelstundenpreis).
  Die Summe dieses Modells entspricht nicht der Rechnung (PV-Anteile werden wie eingekaufter Strom bewertet).

Das Diagramm „Heizung + Warmwasser: Anteil aus PV“ (Tab Solar) zeigt je Monat und Heizsaison, wie viel der Energie für Heizung und Warmwasser rechnerisch aus PV kam, nach dem gewählten Modell.

## Zählersprünge und Tagesbilanz

- **Zählersprünge:** Werte über der Leistungsgrenze eines Kanals werden nicht gespeichert, beim Start aus der Datenbank entfernt und nie mitgerechnet. Grenzen: Auto 22 kW, Heizung/Warmwasser/Heizstab je 15 kW, alles andere 50 kW; je Kanal mit `max_kw` änderbar.
- **Tagesbilanz:** Auto + Heizung + Warmwasser können nicht mehr verbrauchen als das ganze Haus (Netzbezug + PV - Einspeisung). Überschreiten sie das an einem Tag, werden sie an diesem Tag anteilig gekürzt. Der Tab Solar nennt die gekürzte Menge.

Rohwerte prüfen: `docker compose exec tarifvergleich python -m tarifvergleich.check`.

## Heizstab rückwirkend

Für `heat_heater` und `dhw_heater` lädt der Nachlade-Job die Stundenwerte des Heizstab-Zählers aus der HA-Langzeitstatistik. Ob er für Heizung oder Warmwasser lief, ist dort nicht gespeichert und wird geschätzt: Ist einer der beiden Kanäle gemessen, bekommt der andere den Rest; sonst wird nach dem Verbrauch von Heizung und Warmwasser in derselben Stunde aufgeteilt (ersatzweise am selben Tag). Gemessene Werte werden nie überschrieben.
