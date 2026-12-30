"""Konfiguration laden (YAML + Umgebungsvariablen) mit sinnvollen Defaults."""
import copy
import os

import yaml

DEFAULTS = {
    "timezone": "Europe/Berlin",
    "db_path": "/data/tarifvergleich.db",
    "start_date": "2025-10-01",      # ab hier Börsenpreise und HA-Statistik nachladen
    "vat": 0.19,
    "octopus": {
        "base_fee_eur_month": 0.0,
        "feed_in_ct_kwh": 8.0,
        # Brutto-Preise (inkl. MwSt) je Zone, lokale Zeit. Muss 24 h lückenlos abdecken.
        "zones": [
            {"from": "00:00", "to": "02:00", "ct": 28.1},   # ANNAHME, bitte prüfen
            {"from": "02:00", "to": "06:00", "ct": 21.1},
            {"from": "06:00", "to": "12:00", "ct": 28.1},
            {"from": "12:00", "to": "16:00", "ct": 21.1},
            {"from": "16:00", "to": "18:00", "ct": 28.1},
            {"from": "18:00", "to": "21:00", "ct": 33.1},
            {"from": "21:00", "to": "24:00", "ct": 28.1},
        ],
    },
    "tibber": {
        "token": "",
        "home_id": None,
        "base_fee_eur_month": 0.0,
        # Fallback für (Netzentgelte + Abgaben + Aufschlag, brutto, ct/kWh), solange noch
        # keine Tibber-Preise zur Kalibrierung vorliegen. Wird automatisch überschrieben.
        "offset_ct_gross": 15.3,
        # Einspeisevergütung bei Tibber: "same_as_octopus" | Zahl (ct/kWh) | "spot"
        "feed_in": "same_as_octopus",
        "feed_in_spot_fee_ct": 0.0,
    },
    "spot": {
        "bidding_zone": "DE-LU",
        "base_url": "https://api.energy-charts.info",
        "fallback": "smard",  # Ersatzquelle, wenn Energy-Charts ausfällt (nur DE-LU); "" = aus
    },
    "ev": {
        # Zeitfenster, in dem das Auto laden darf (lokale Zeit) und max. Ladeleistung.
        "shift_window": ["20:00", "07:00"],
        "max_kw": 11.0,
    },
    "dhw": {
        # Warmwasser-Bereitung der Wärmepumpe (Kanal "dhw"): wird als zusammenhängender Block
        # in die günstigste Zeit dieses Fensters gelegt (warm + günstig). duration_min = Dauer.
        "window": ["10:00", "16:00"],
        "duration_min": 60,
        # Verlauf der Leistung innerhalb des Blocks (Anteile je Viertelstunde, z. B. [1, 2, 3, 4]).
        # "auto" = aus deinen Messdaten lernen, "linear" = gleichmäßig. Warmwasser ist progressiv.
        "profile": "auto",
    },
    "battery": {
        # Batterie-Arbitrage in den optimierten Szenarien (beide Tarife): aus dem Netz laden, wenn es günstig ist,
        # und zu teuren Zeiten das Haus damit versorgen. Aus: enabled: false.
        "enabled": True,
        "capacity_kwh": 12.0,        # Nennkapazität
        "usable_share": 0.9,         # nutzbarer Anteil (Reserve, Entladetiefe)
        "max_kw": 5.0,               # max. Lade-/Entladeleistung
        "round_trip_eff": 1.0,       # Wirkungsgrad Laden + Entladen zusammen (1.0 = verlustfrei; realistisch ca. 0.90)
        "wear_ct_per_kwh": 0.0,      # Verschleißkosten je entladener kWh (0 = ignoriert; realistisch ca. 3)
        # Tage mit viel Einspeisung: PV füllt die Batterie ohnehin, die Kapazität für Netzladung sinkt um die Tageseinspeisung.
        "pv_reduces_capacity": True,
    },
    "home_assistant": {"url": "http://homeassistant:8123", "token": ""},
    # Lange PV-Historie für den Vergleich mit dem Normalertrag (Tab Solar). Quelle: CSV-Export aus dem Portal
    # (API-Zugang im Monitoring-Portal unter Admin -> Zugriffssteuerung) und/oder eine CSV-Datei.
    # Standort für das Wetter (Open-Meteo, ohne Schlüssel): Temperatur und Sonnenscheindauer je Monat im Vergleich zum Normalwert
    "location": {"lat": None, "lon": None, "history_start": "2015-01-01"},
    "billing_day": 12,   # Abrechnungsmonat: vom 12. bis zum 11. des Folgemonats (Schnellwahl im Dashboard)
    # Export der Stromkosten eines Abrechnungsmonats nach Actual Budget (Split der Stromrechnung); Passwort per .env
    "actual": {"url": "", "budget": "", "account": "", "password": "", "encryption_password": "", "search_days_after": 40,
               "categories": {"ev": "Auto laden", "dhw": "Warmwasser", "heat": "Heizen", "rest": "Haus"}},
    "heating_season": {"start_month": 9, "end_month": 5},   # Heizsaison für die Staffelung im Solar-Tab (September bis Mai)
    "pv_history_csv": "",            # optional: CSV mit Datum;kWh je Zeile (z. B. aus dem Portal exportiert)
    "pv_history_unit": "kWh",        # Einheit der CSV-Werte: kWh oder Wh
    "evcc": {"url": "http://evcc:7070"},
    # Logische Kanäle -> Datenquelle. Pflicht: grid_import. Optional: grid_export, ev, dhw.
    # source: ha   -> entity: <Entity-ID eines kumulativen Energiezählers>
    # source: evcc -> path: <Punkt-Pfad in /api/state, z.B. loadpoints.0.chargeTotalImport>
    # Optional je Kanal: factor (Multiplikator auf kWh), unit (Wh|kWh|MWh, Standard: aus HA)
    "channels": {},
    "web": {"port": 8765},
}


def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load(path=None):
    path = path or os.environ.get("TV_CONFIG") or "/config/config.yaml"
    user = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            user = yaml.safe_load(f) or {}
    cfg = _merge(DEFAULTS, user)
    if os.environ.get("TV_DB"):
        cfg["db_path"] = os.environ["TV_DB"]
    if os.environ.get("TIBBER_TOKEN"):
        cfg["tibber"]["token"] = os.environ["TIBBER_TOKEN"]
    if os.environ.get("ACTUAL_PASSWORD"):
        cfg["actual"]["password"] = os.environ["ACTUAL_PASSWORD"]
    if os.environ.get("ACTUAL_ENCRYPTION_PASSWORD"):
        cfg["actual"]["encryption_password"] = os.environ["ACTUAL_ENCRYPTION_PASSWORD"]
    if os.environ.get("HA_TOKEN"):
        cfg["home_assistant"]["token"] = os.environ["HA_TOKEN"]
    cfg["_path"] = path
    cfg["_exists"] = os.path.exists(path)
    return cfg
