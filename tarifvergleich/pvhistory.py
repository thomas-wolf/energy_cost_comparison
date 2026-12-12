"""Lange PV-Erzeugungshistorie (Tageswerte) für den Vergleich mit dem Normalertrag.

Quellen:
  * SolarEdge-Monitoring-API: GET /site/<id>/energy?timeUnit=DAY (höchstens ein Jahr je Abfrage), Werte in Wh.
  * CSV-Datei (pv_history_csv): je Zeile Datum und Tagesertrag, Trenner ; , oder Tab, Kopfzeile wird übersprungen.
"""
import re
from datetime import date, datetime, timedelta

from .fetch import http_json

BASE = "https://monitoringapi.solaredge.com"


def _upsert(db, rows, source, overwrite):
    if not rows:
        return 0
    verb = "INSERT OR REPLACE" if overwrite else "INSERT OR IGNORE"
    with db.conn() as c:
        c.executemany(f"{verb} INTO pv_daily(day, kwh, source) VALUES (?,?,?)", [(d, k, source) for d, k in rows])
    return len(rows)


def parse_energy(data):
    """SolarEdge-Antwort -> Liste (YYYY-MM-DD, kWh). Wertlose Tage (null) entfallen."""
    e = (data or {}).get("energy") or {}
    unit = str(e.get("unit", "Wh")).lower()
    out = []
    for v in e.get("values") or []:
        if v.get("value") is None or not v.get("date"):
            continue
        val = float(v["value"])
        out.append((str(v["date"])[:10], val / 1000.0 if unit == "wh" else val))
    return out


def sync_solaredge(cfg, db):
    se = cfg.get("solaredge") or {}
    key, site = se.get("api_key"), se.get("site_id")
    if not key or not site:
        return None
    today = date.today()
    last = db.kv_get("solaredge_last_day")
    if last:
        start = date.fromisoformat(last) - timedelta(days=3)  # letzte Tage nochmal holen (Nachmeldungen)
    elif se.get("start_date"):
        start = date.fromisoformat(str(se["start_date"]))
    else:
        dp = http_json(f"{BASE}/site/{site}/dataPeriod?api_key={key}")
        start = date.fromisoformat(str(dp["dataPeriod"]["startDate"])[:10])
    n, newest = 0, None
    while start <= today:
        end = min(start + timedelta(days=359), today)  # DAY: höchstens ein Jahr je Abfrage
        data = http_json(f"{BASE}/site/{site}/energy?timeUnit=DAY&startDate={start}&endDate={end}&api_key={key}", timeout=60)
        rows = parse_energy(data)
        n += _upsert(db, rows, "solaredge", True)
        if rows:
            newest = max(newest or "", max(d for d, _ in rows))
        start = end + timedelta(days=1)
    if newest:
        db.kv_set("solaredge_last_day", newest)
    return f"SolarEdge: {n} Tageswerte geladen (bis {newest or 'keine Daten'})"


def parse_csv(text, unit="kWh"):
    out = []
    for line in text.splitlines():
        delim = ";" if ";" in line else "\t" if "\t" in line else ","  # Dezimalkomma nur bei Semikolon-Dateien
        parts = [p.strip() for p in line.split(delim) if p.strip()]
        if len(parts) < 2:
            continue
        d = None
        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M"):
            try:
                d = datetime.strptime(parts[0], fmt).date()
                break
            except ValueError:
                continue
        if d is None:
            continue  # Kopfzeile o. ä.
        try:
            v = float(parts[1].replace(",", "."))
        except ValueError:
            continue
        out.append((d.isoformat(), v / 1000.0 if unit.lower() == "wh" else v))
    return out


_MONTHS = {"jan": 1, "feb": 2, "mär": 3, "mar": 3, "apr": 4, "mai": 5, "may": 5, "jun": 6, "jul": 7, "aug": 8,
           "sep": 9, "okt": 10, "oct": 10, "nov": 11, "dez": 12, "dec": 12}


def parse_monthly_csv(text):
    """Monatswerte, wie das SolarEdge-Portal sie exportiert: "Jan. 2021","0.16" mit Einheit in der Kopfzeile (MWh/kWh/Wh).

    Führende Nullmonate fallen weg, ebenso der erste Monat mit Ertrag (Inbetriebnahme, meist nur teilweise).
    Gibt [(YYYY-MM, kWh)] zurück; leer, wenn die Datei kein Monatsexport ist.
    """
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    head = lines[0].lower()
    mult = 1000.0 if "(mwh)" in head else 0.001 if "(wh)" in head else 1.0
    out = []
    for line in lines[1:]:
        delim = ";" if ";" in line else ","
        parts = [p.strip().strip('"') for p in line.split(delim, 1 if delim == "," else -1)]
        if len(parts) < 2:
            continue
        m = re.match(r"^([A-Za-zÄÖÜäöüß]+)\.?\s+(\d{4})$", parts[0])
        if m:
            mon = _MONTHS.get(m.group(1).lower()[:3])
            key = f"{m.group(2)}-{mon:02d}" if mon else None
        else:
            m = re.match(r"^(\d{4})-(\d{2})$", parts[0]) or None
            key = f"{m.group(1)}-{m.group(2)}" if m else None
        if not key:
            return []  # keine Monatsdatei (z. B. Jahres- oder Tagesexport)
        try:
            out.append((key, float(parts[1].replace(",", ".")) * mult))
        except ValueError:
            continue
    while out and out[0][1] <= 0:
        out.pop(0)
    return out[1:]


def sync_csv(cfg, db):
    paths = cfg.get("pv_history_csv") or []
    if isinstance(paths, str):
        paths = [paths]
    msgs = []
    for path in paths:
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
        monthly = parse_monthly_csv(text)
        if monthly:
            with db.conn() as c:
                c.executemany("INSERT OR REPLACE INTO pv_monthly(month, kwh, source) VALUES (?,?,'csv')", monthly)
            msgs.append(f"CSV {path}: {len(monthly)} Monatswerte")
            continue
        rows = parse_csv(text, cfg.get("pv_history_unit", "kWh"))
        # API-Werte haben Vorrang: die CSV füllt nur Tage, die noch fehlen
        msgs.append(f"CSV {path}: {_upsert(db, rows, 'csv', False)} Tageswerte gelesen" if rows else f"CSV {path}: übersprungen (kein Monats- oder Tagesexport, z. B. Jahresübersicht)")
    return " · ".join(msgs) or None


def sync(cfg, db):
    msgs = [m for m in (sync_solaredge(cfg, db), sync_csv(cfg, db)) if m]
    return " · ".join(msgs) if msgs else "keine Historienquelle konfiguriert (solaredge.api_key/site_id oder pv_history_csv)"
