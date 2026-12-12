"""Lange PV-Erzeugungshistorie für den Vergleich mit dem Normalertrag, aus CSV-Dateien (pv_history_csv).

Unterstützt: Monatswerte (Portal-Export "Messzeit","Energie (MWh)") und Tageswerte (Datum, Wert; Trenner ; , oder Tab).
"""
import re
from datetime import datetime


def _upsert(db, rows, source, overwrite):
    if not rows:
        return 0
    verb = "INSERT OR REPLACE" if overwrite else "INSERT OR IGNORE"
    with db.conn() as c:
        c.executemany(f"{verb} INTO pv_daily(day, kwh, source) VALUES (?,?,?)", [(d, k, source) for d, k in rows])
    return len(rows)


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
    return sync_csv(cfg, db) or "keine Historie konfiguriert (pv_history_csv)"
