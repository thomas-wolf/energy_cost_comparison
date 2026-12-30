"""Preis-Collector: Börsenpreise (Energy-Charts, bei Ausfall SMARD; historisch) und Tibber (ab heute, Viertelstunde)."""
import logging
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .fetch import http_json

log = logging.getLogger("prices")

Q = 900


# ---------------------------------------------------------------- Energy-Charts
def _parse_ec_ts(v):
    if isinstance(v, (int, float)):
        return int(v / 1000) if v > 1e11 else int(v)
    return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())


def parse_energy_charts(js):
    """Akzeptiert das v1-Format (unix_seconds/price) und tolerant das v2-Format (data/values).
    Liefert [(ts, eur_mwh)] (None-Preise werden verworfen)."""
    pts = []
    if "unix_seconds" in js and "price" in js:
        pts = list(zip(js["unix_seconds"], js["price"]))
    elif isinstance(js.get("data"), list):
        for rec in js["data"]:
            vals = rec.get("values") or {}
            if not vals:
                continue
            key = next((k for k in vals if "price" in k.lower()), next(iter(vals)))
            pts.append((_parse_ec_ts(rec["timestamp"]), vals[key]))
    return [(int(t), float(p)) for t, p in pts if p is not None]


def expand_quarters(pts):
    """Stundenwerte (Daten vor Okt. 2025) auf 4 Viertelstunden verteilen."""
    if len(pts) < 2:
        return pts
    pts = sorted(pts)
    step = min(b[0] - a[0] for a, b in zip(pts, pts[1:]) if b[0] > a[0])
    if step >= 3000:
        return [(t + k * Q, p) for t, p in pts for k in range(4)]
    return pts


# ---------------------------------------------------------------- SMARD (Bundesnetzagentur), Ersatz bei Ausfall
SMARD_URL = "https://www.smard.de/app/chart_data/4169/DE-LU"  # 4169 = Day-Ahead-Preis DE/LU in EUR/MWh


def fetch_energy_charts(cfg, a, b):
    base, bzn = cfg["spot"]["base_url"].rstrip("/"), cfg["spot"]["bidding_zone"]
    js = http_json(f"{base}/price?bzn={bzn}&start={a.isoformat()}&end={b.isoformat()}", timeout=60)
    return expand_quarters(parse_energy_charts(js))


def fetch_smard(cfg, a, b):
    """Viertelstundenpreise der lokalen Tage a..b. SMARD liefert Wochendateien, der Index nennt deren Startzeiten."""
    tz = ZoneInfo(cfg["timezone"])
    t0 = int(datetime(a.year, a.month, a.day, tzinfo=tz).timestamp())
    e = b + timedelta(days=1)
    t1 = int(datetime(e.year, e.month, e.day, tzinfo=tz).timestamp())
    weeks = sorted(http_json(f"{SMARD_URL}/index_quarterhour.json", timeout=60)["timestamps"])
    pts = []
    for i, w in enumerate(weeks):
        w_end = weeks[i + 1] / 1000 if i + 1 < len(weeks) else float("inf")
        if w / 1000 < t1 and w_end > t0:
            js = http_json(f"{SMARD_URL}/4169_DE-LU_quarterhour_{w}.json", timeout=60)
            pts += [(int(t / 1000), float(v)) for t, v in js["series"] if v is not None and t0 <= t / 1000 < t1]
    return pts


def sync_spot(cfg, db, tariffs=None):
    tz = ZoneInfo(cfg["timezone"])
    start = date.fromisoformat(str(cfg["start_date"]))
    with db.conn() as c:
        r = c.execute("SELECT MAX(ts) AS m FROM spot").fetchone()
    if r["m"]:
        start = max(start, datetime.fromtimestamp(r["m"], tz).date() - timedelta(days=2))
    end = datetime.now(tz).date() + timedelta(days=1)
    today = datetime.now(tz).date()
    fallback = cfg["spot"].get("fallback") == "smard" and cfg["spot"]["bidding_zone"] == "DE-LU"
    total, a, first, reason = 0, start, True, None  # reason: warum Energy-Charts in diesem Lauf nicht genutzt wird
    while a <= end:
        b = min(a + timedelta(days=44), end)
        pts = []
        if reason is None:
            if not first:
                time.sleep(31)  # Energy-Charts: 2 Anfragen/Minute
            first = False
            try:
                pts = fetch_energy_charts(cfg, a, b)
                need = min(b, today)  # morgen fehlt bis zum Nachmittag, das ist kein Fehler
                if not pts or datetime.fromtimestamp(max(t for t, _ in pts), tz).date() < need:
                    raise RuntimeError(f"keine Preise bis {need}")
            except Exception as e:
                if not fallback:
                    raise
                reason = str(e)[:150]
                log.warning("Energy-Charts: %s, nutze SMARD", reason)
        if reason is not None:
            try:
                pts = fetch_smard(cfg, a, b) or pts
            except Exception as e:
                if not pts:
                    raise RuntimeError(f"Energy-Charts: {reason}; SMARD: {e}") from e
                log.warning("SMARD: %s", e)
            if not pts:
                raise RuntimeError(f"Energy-Charts: {reason}; SMARD: keine Preise für {a} bis {b}")
        with db.conn() as c:
            c.executemany("INSERT OR REPLACE INTO spot(ts, eur_mwh) VALUES(?,?)", pts)
        total += len(pts)
        a = b + timedelta(days=1)
    recalibrate(cfg, db)
    if tariffs:
        tariffs.refresh_calibration()
    return f"{total} Börsenpreis-Viertelstunden ({start} bis {end})" + (
        f", Ersatzquelle SMARD (Energy-Charts: {reason})" if reason else "")


# ---------------------------------------------------------------- Tibber
TIBBER_URL = "https://api.tibber.com/v1-beta/gql"
_FIELDS = "total energy tax startsAt"
Q_QUARTER = ("{ viewer { homes { id currentSubscription { priceInfo(resolution: QUARTER_HOURLY) "
             "{ today { %s } tomorrow { %s } } } } } }") % (_FIELDS, _FIELDS)
Q_HOURLY = ("{ viewer { homes { id currentSubscription { priceInfo "
            "{ today { %s } tomorrow { %s } } } } } }") % (_FIELDS, _FIELDS)


def _tibber_query(token, q):
    js = http_json(TIBBER_URL, method="POST", headers={"Authorization": f"Bearer {token}"},
                   body={"query": q}, timeout=30)
    if js.get("errors"):
        raise RuntimeError("Tibber: " + "; ".join(e.get("message", "?") for e in js["errors"])[:300])
    return js["data"]["viewer"]["homes"]


def sync_tibber(cfg, db, tariffs=None):
    token = cfg["tibber"]["token"]
    if not token:
        raise RuntimeError("Kein Tibber-Token konfiguriert (tibber.token oder TIBBER_TOKEN)")
    try:
        homes = _tibber_query(token, Q_QUARTER)
    except RuntimeError as e:
        if "resolution" not in str(e).lower():
            raise
        homes = _tibber_query(token, Q_HOURLY)
    home = None
    for h in homes:
        if cfg["tibber"]["home_id"] and h["id"] != cfg["tibber"]["home_id"]:
            continue
        if h.get("currentSubscription"):
            home = h
            break
    if not home:
        # Ohne Tibber-Vertrag liefert die API keine Preise: Tibber-Preise werden dann aus den Börsenpreisen
        # plus tibber.offset_ct_gross modelliert. Das ist kein Fehler, nur eine Einschränkung.
        return "Kein Tibber-Home mit aktivem Vertrag (home_id prüfen) – Tibber-Preise werden modelliert"
    info = home["currentSubscription"]["priceInfo"]
    rows = []
    for e in (info.get("today") or []) + (info.get("tomorrow") or []):
        ts = int(datetime.fromisoformat(e["startsAt"]).timestamp())
        rows.append((ts, e["total"] * 100.0, (e.get("energy") or 0) * 100.0, (e.get("tax") or 0) * 100.0))
    if len(rows) >= 2:  # Stundenpreise (Fallback) auf Viertelstunden verteilen
        step = min(b[0] - a[0] for a, b in zip(rows, rows[1:]) if b[0] > a[0])
        if step >= 3000:
            rows = [(t + k * Q, *rest) for t, *rest in rows for k in range(4)]
    now = int(time.time())
    with db.conn() as c:
        c.executemany("INSERT OR REPLACE INTO tibber(ts, total_ct, energy_ct, tax_ct, fetched) VALUES(?,?,?,?,?)",
                      [(t, tot, en, tax, now) for t, tot, en, tax in rows])
    recalibrate(cfg, db)
    if tariffs:
        tariffs.refresh_calibration()
    return f"{len(rows)} Tibber-Preise gespeichert"


# ---------------------------------------------------------------- Kalibrierung
def recalibrate(cfg, db):
    """Tibber-Aufschlag (brutto, ct/kWh) = Median( Tibber-Total - (1+MwSt) * Börsenpreis ).
    Damit lassen sich vergangene Tibber-Preise aus den Börsenpreisen nachrechnen."""
    vat = float(cfg["vat"])
    with db.conn() as c:
        rows = c.execute("SELECT t.total_ct AS tot, s.eur_mwh AS spot FROM tibber t "
                         "JOIN spot s ON s.ts = t.ts").fetchall()
    if len(rows) < 8:
        return None
    offs = [r["tot"] - (1 + vat) * r["spot"] / 10.0 for r in rows]
    cal = {"offset": round(statistics.median(offs), 3), "n": len(offs),
           "spread": round(statistics.pstdev(offs), 3), "updated": int(time.time())}
    db.kv_set("tibber_calib", cal)
    return cal
