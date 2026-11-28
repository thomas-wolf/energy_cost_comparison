"""Verbrauchs-Collector: kumulative Energiezähler (Home Assistant / evcc) -> Viertelstundenwerte."""
import json
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .fetch import http_json

log = logging.getLogger("meters")
Q = 900
UNIT_TO_KWH = {"wh": 0.001, "kwh": 1.0, "mwh": 1000.0}


def _ha_headers(cfg):
    return {"Authorization": f"Bearer {cfg['home_assistant']['token']}"}


def _read_ha(cfg, spec):
    url = f"{cfg['home_assistant']['url'].rstrip('/')}/api/states/{spec['entity']}"
    js = http_json(url, headers=_ha_headers(cfg), timeout=15)
    st = js.get("state")
    if st in (None, "unknown", "unavailable", ""):
        raise RuntimeError(f"{spec['entity']}: Zustand '{st}'")
    unit = (spec.get("unit") or js.get("attributes", {}).get("unit_of_measurement") or "kWh").lower()
    if unit not in UNIT_TO_KWH:
        raise RuntimeError(f"{spec['entity']}: Einheit '{unit}' nicht unterstützt (kWh/Wh/MWh)")
    return float(st) * UNIT_TO_KWH[unit]


def _dig(obj, path):
    for part in str(path).split("."):
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    return obj


def _read_evcc(cfg, spec, cache):
    if "evcc" not in cache:
        cache["evcc"] = http_json(f"{cfg['evcc']['url'].rstrip('/')}/api/state", timeout=15)
    st = cache["evcc"]
    st = st.get("result", st)  # ältere evcc-Versionen kapseln in "result"
    unit = (spec.get("unit") or "kWh").lower()
    return float(_dig(st, spec["path"])) * UNIT_TO_KWH[unit]


def read_channel(cfg, spec, cache):
    src = spec.get("source", "ha")
    v = _read_ha(cfg, spec) if src == "ha" else _read_evcc(cfg, spec, cache) if src == "evcc" else None
    if v is None:
        raise RuntimeError(f"Unbekannte Quelle '{src}'")
    return v * float(spec.get("factor", 1.0))


def collect(cfg, db, now=None):
    """Einmal pro Viertelstunde aufrufen: liest alle Kanäle, schreibt kWh je Intervall."""
    channels = cfg.get("channels") or {}
    if not channels:
        raise RuntimeError("Keine channels konfiguriert")
    now = int(now or time.time())
    boundary = now - now % Q
    cache, ok, errs = {}, 0, []
    for name, spec in channels.items():
        try:
            v = read_channel(cfg, spec, cache)
        except Exception as e:  # einzelner Kanal darf andere nicht blockieren
            errs.append(f"{name}: {e}")
            continue
        with db.conn() as c:
            prev = c.execute("SELECT ts, value FROM reading WHERE channel=?", (name,)).fetchone()
            if prev:
                gap = (boundary - prev["ts"]) // Q
                if gap >= 1 and v >= prev["value"] - 1e-9:
                    per = (v - prev["value"]) / gap
                    res = "q" if gap == 1 else "gap"
                    c.executemany("INSERT OR REPLACE INTO energy(ts, channel, kwh, res) VALUES(?,?,?,?)",
                                  [(prev["ts"] + i * Q, name, per, res) for i in range(gap)])
                elif v < prev["value"] - 1e-9:
                    log.warning("Zähler %s zurückgesetzt (%.3f -> %.3f), Intervall verworfen", name, prev["value"], v)
            if not prev or boundary > prev["ts"]:
                c.execute("INSERT OR REPLACE INTO reading(channel, ts, value) VALUES(?,?,?)", (name, boundary, v))
        ok += 1
    msg = f"{ok}/{len(channels)} Kanäle gelesen"
    if errs:
        msg += " – Fehler: " + "; ".join(errs)
    if ok == 0:
        raise RuntimeError(msg)
    return msg


# ---------------------------------------------------------------- Backfill aus HA-Langzeitstatistik
def backfill_ha(cfg, db):
    """Stundenwerte aus der HA-Statistik holen und gleichmäßig auf Viertelstunden verteilen.
    Überschreibt nie vorhandene (genauere) Werte."""
    from websockets.sync.client import connect  # lazy: nur hier gebraucht

    ha_channels = {n: s for n, s in (cfg.get("channels") or {}).items() if s.get("source", "ha") == "ha"}
    if not ha_channels:
        return "keine HA-Kanäle"
    tz = ZoneInfo(cfg["timezone"])
    url = cfg["home_assistant"]["url"].rstrip("/").replace("https://", "wss://").replace("http://", "ws://")
    start = datetime.fromisoformat(str(cfg["start_date"])).replace(tzinfo=tz)
    end = datetime.now(tz).replace(minute=0, second=0, microsecond=0)  # nur volle Stunden
    ids = {spec["entity"]: n for n, spec in ha_channels.items()}
    inserted = 0
    with connect(f"{url}/api/websocket", open_timeout=15, max_size=64 * 1024 * 1024) as ws:
        json.loads(ws.recv())  # auth_required
        ws.send(json.dumps({"type": "auth", "access_token": cfg["home_assistant"]["token"]}))
        if json.loads(ws.recv()).get("type") != "auth_ok":
            raise RuntimeError("HA-Websocket: Authentifizierung fehlgeschlagen")

        def call(i, payload):
            ws.send(json.dumps({"id": i, **payload}))
            while True:
                m = json.loads(ws.recv(timeout=120))
                if m.get("id") == i:
                    if not m.get("success", True):
                        raise RuntimeError(f"HA: {m.get('error')}")
                    return m["result"]

        meta = call(1, {"type": "recorder/get_statistics_metadata", "statistic_ids": list(ids)})
        units = {m["statistic_id"]: (m.get("statistics_unit_of_measurement") or "kWh").lower() for m in meta}
        res = call(2, {"type": "recorder/statistics_during_period", "start_time": start.isoformat(),
                       "end_time": end.isoformat(), "statistic_ids": list(ids), "period": "hour",
                       "types": ["change"]})
    for eid, rows in res.items():
        name, spec = ids[eid], ha_channels[ids[eid]]
        f = UNIT_TO_KWH.get(units.get(eid, "kwh"), 1.0) * float(spec.get("factor", 1.0))
        out = []
        for r in rows:
            ch = r.get("change")
            if ch is None:
                continue
            s = r["start"]
            ts = int(s / 1000) if isinstance(s, (int, float)) else int(datetime.fromisoformat(s).timestamp())
            kwh = max(float(ch), 0.0) * f / 4.0
            out += [(ts + i * Q, name, kwh, "h") for i in range(4)]
        with db.conn() as c:
            before = c.total_changes
            c.executemany("INSERT OR IGNORE INTO energy(ts, channel, kwh, res) VALUES(?,?,?,?)", out)
            inserted += c.total_changes - before
    return f"{inserted} Viertelstunden aus HA-Stundenstatistik ergänzt"
