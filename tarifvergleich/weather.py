"""Tageswetter von Open-Meteo (kostenlos, ohne API-Schlüssel) für den Vergleich mit dem Normalwert.

  * Archiv (ERA5, ab 1940, rund 5 Tage verzögert):  archive-api.open-meteo.com/v1/archive
  * Letzte Tage (past_days):                         api.open-meteo.com/v1/forecast
Gespeichert werden Mitteltemperatur (°C) und Sonnenscheindauer (Stunden) je lokalem Tag.
"""
from datetime import date, timedelta

from .fetch import http_json

ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
FORECAST = "https://api.open-meteo.com/v1/forecast"
VARS = "temperature_2m_mean,sunshine_duration"


def parse_daily(data):
    """Open-Meteo-Antwort -> Liste (Tag, Temperatur °C, Sonnenstunden). Sonnenscheindauer kommt in Sekunden."""
    d = (data or {}).get("daily") or {}
    unit = ((data or {}).get("daily_units") or {}).get("sunshine_duration", "s")
    div = 1.0 if str(unit).lower().startswith("h") else 3600.0
    out = []
    for i, day in enumerate(d.get("time") or []):
        t = (d.get("temperature_2m_mean") or [None] * (i + 1))[i]
        sun = (d.get("sunshine_duration") or [None] * (i + 1))[i]
        if t is None and sun is None:
            continue
        out.append((str(day)[:10], t, (sun / div) if sun is not None else None))
    return out


def _get(url, params, tz):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    return http_json(f"{url}?{q}&daily={VARS}&timezone={tz.replace('/', '%2F')}", timeout=60)


def sync(cfg, db):
    loc = cfg.get("location") or {}
    lat, lon = loc.get("lat"), loc.get("lon")
    if lat is None or lon is None:
        return "Wetter: location.lat/lon nicht gesetzt (Wetterspalten bleiben aus)"
    tz = cfg["timezone"]
    today = date.today()
    first = db.kv_get("weather_archive_to")
    start = date.fromisoformat(first) + timedelta(days=1) if first else date.fromisoformat(str(loc.get("history_start", "2015-01-01")))
    arch_end = today - timedelta(days=6)  # ERA5 hinkt etwa fünf Tage hinterher
    rows = []
    if start <= arch_end:
        rows += parse_daily(_get(ARCHIVE, {"latitude": lat, "longitude": lon, "start_date": start, "end_date": arch_end}, tz))
        db.kv_set("weather_archive_to", arch_end.isoformat())
    rows += parse_daily(_get(FORECAST, {"latitude": lat, "longitude": lon, "past_days": 14, "forecast_days": 1}, tz))
    with db.conn() as c:
        c.executemany("INSERT OR REPLACE INTO weather_daily(day, temp_mean, sun_h) VALUES (?,?,?)", rows)
    return f"Wetter: {len(rows)} Tageswerte aktualisiert"
