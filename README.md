# Tarifvergleich: Octopus vs. Tibber

Vergleicht auf Viertelstundenbasis, was dein tatsächlicher Verbrauch bei Octopus (feste Tageszonen) und bei Tibber (dynamisch) gekostet hätte, inklusive Variante mit Auto-Laden in den günstigsten Nachtzeiten. Läuft als ein Docker-Container auf dem Raspi, Dashboard auf Port 8080.

## Start

```bash
cp config/config.example.yaml config/config.yaml   # anpassen (siehe unten)
docker compose up -d --build
# Dashboard: http://<raspi>:8080
```

Zum Ausprobieren ohne echte Daten: `python -m tarifvergleich.demo /tmp/demo.db` und danach `TV_DB=/tmp/demo.db python -m tarifvergleich`.

## Was du eintragen musst

1. `tibber.token` (oder `TIBBER_TOKEN`).
2. `home_assistant.token` (Long-Lived Access Token) und `home_assistant.url`.
3. `channels`: kumulative kWh-Zähler für `grid_import` (Pflicht), `grid_export` und `ev` (optional). Quelle `ha` (Entity-ID) oder `evcc` (Pfad in `/api/state`). Einheit Wh/kWh/MWh wird aus HA erkannt.
4. Grundgebühren beider Tarife und die Einspeisevergütung. Standardwert 0 beziehungsweise 8 ct, das verfälscht den Vergleich.
5. Octopus-Zonen prüfen: **0–2 Uhr ist als 28,1 ct angenommen**, weil nur 2–24 Uhr genannt waren.

## Datenfluss

| Job | Takt | Aufgabe |
|---|---|---|
| `meters` | alle 15 min | liest Zähler, speichert die Differenz je Viertelstunde |
| `tibber` | stündlich | holt Viertelstundenpreise heute/morgen (Tibber kann nicht rückwärts) |
| `spot` | alle 3 h | Börsenpreise (Energy-Charts, DE-LU) ab `start_date`, rechnet damit Tibber-Preise der Vergangenheit nach |
| `backfill` | beim Start, täglich | holt die HA-Stundenstatistik für die Zeit vor dem ersten Lauf (auf Viertelstunden verteilt) |

Kalibrierung: Tibber-Preis ≈ (1 + MwSt) × Börsenpreis + Aufschlag. Der Aufschlag (Netzentgelte, Abgaben, Marge) wird als Median aus den echten Tibber-Preisen bestimmt, sobald welche vorliegen. Der Wert steht unter „Datenstand & Jobs".

## Szenarien

- **Octopus (Ist)** und **Tibber (gleicher Verbrauch)**: konservativ, ohne Verhaltensänderung.
- **Tibber optimiert**: Netz-Ladeenergie des Autos (je Viertelstunde `min(ev, netzbezug)`) wird innerhalb von `ev.shift_window` auf die günstigsten Viertelstunden gelegt, begrenzt durch `ev.max_kw`.
- **Octopus optimiert**: dieselben Verschiebungen für Octopus, damit der Vergleich fair ist.
- Mit Kanal `dhw` (Strom der WP nur für Warmwasser) wird der Warmwasser-Block als zusammenhängende Stunde in die günstigste Zeit von `dhw.window` gelegt. Bei Octopus ändert das kaum etwas, weil 12–16 Uhr ohnehin eine einheitliche günstige Zone ist.

Nicht enthalten: Batterie-Arbitrage, Haushaltsgeräte, Wärmepumpe, zeitvariable Netzentgelte. Das stellt Tibber eher schlechter dar, als es mit Steuerung wäre.

## Hinweise

- Ein dynamischer Tarif setzt ein intelligentes Messsystem (iMSys) voraus.
- Energy-Charts erlaubt 2 Anfragen/Minute; der Backfill wartet entsprechend. Format der Antwort (`unix_seconds`/`price`) ist tolerant geparst; falls der Job `spot` fehlschlägt, steht die Meldung im Dashboard.
- Daten liegen in `data/tarifvergleich.db` (SQLite) und lassen sich beliebig weiter auswerten.
- Tests: `python tests/test_core.py`.
