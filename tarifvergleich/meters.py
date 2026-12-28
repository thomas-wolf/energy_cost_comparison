"""Verbrauchs-Collector: Home Assistant / evcc -> Viertelstundenwerte (kWh).

Kanal-Arten (`kind` je Kanal, Standard `counter`):
  counter  kumulativer Energiezähler (kWh/Wh/MWh, steigend)
  session  Zähler, der regelmäßig auf 0 zurückspringt (Ladesession, Tageszähler; Alias: daily)
  gated    Zähler, dessen Zuwachs nur zählt, solange ein Bedingungs-Sensor erfüllt ist (gate: {entity, equals})
  power    Momentanleistung (W/kW): wird alle ~30 s abgetastet und zu kWh integriert;
           `direction: positive|negative` trennt Bezug und Einspeisung eines vorzeichenbehafteten Sensors
"""
import json
import logging
import threading
import time
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

from .fetch import http_json

log = logging.getLogger("meters")
Q = 900
UNIT_TO_KWH = {"wh": 0.001, "kwh": 1.0, "mwh": 1000.0}
UNIT_TO_KW = {"w": 0.001, "kw": 1.0, "mw": 1000.0}

_power_lock = threading.Lock()
_power = {}  # Kanal -> {"cum": kWh seit Start, "last": (t, kW) | None, "hist": deque[(t, cum)]}


def _ha_headers(cfg):
    return {"Authorization": f"Bearer {cfg['home_assistant']['token']}"}


def _ha_state(cfg, spec):
    url = f"{cfg['home_assistant']['url'].rstrip('/')}/api/states/{spec['entity']}"
    js = http_json(url, headers=_ha_headers(cfg), timeout=15)
    st = js.get("state")
    if st in (None, "unknown", "unavailable", ""):
        raise RuntimeError(f"{spec['entity']}: Zustand '{st}'")
    unit = (spec.get("unit") or js.get("attributes", {}).get("unit_of_measurement") or "").lower()
    return float(st), unit


def _read_ha(cfg, spec):
    v, unit = _ha_state(cfg, spec)
    unit = unit or "kwh"
    if unit not in UNIT_TO_KWH:
        raise RuntimeError(f"{spec['entity']}: Einheit '{unit}' nicht unterstützt (kWh/Wh/MWh)")
    return v * UNIT_TO_KWH[unit]


def _dig(obj, path):
    for part in str(path).split("."):
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    return obj


def _evcc_value(cfg, spec, cache):
    if "evcc" not in cache:
        cache["evcc"] = http_json(f"{cfg['evcc']['url'].rstrip('/')}/api/state", timeout=15)
    st = cache["evcc"]
    st = st.get("result", st)  # ältere evcc-Versionen kapseln in "result"
    return float(_dig(st, spec["path"]))


def read_channel(cfg, spec, cache):
    """Energie-Zählerstand in kWh (counter/session)."""
    src = spec.get("source", "ha")
    if src == "ha":
        v = _read_ha(cfg, spec)
    elif src == "evcc":
        v = _evcc_value(cfg, spec, cache) * UNIT_TO_KWH[(spec.get("unit") or "kWh").lower()]
    else:
        raise RuntimeError(f"Unbekannte Quelle '{src}'")
    return v * float(spec.get("factor", 1.0))


def _read_power_kw(cfg, spec, cache):
    src = spec.get("source", "ha")
    if src == "ha":
        v, unit = _ha_state(cfg, spec)
        unit = unit or "w"
        if unit not in UNIT_TO_KW:
            raise RuntimeError(f"{spec['entity']}: Leistungseinheit '{unit}' nicht unterstützt (W/kW/MW)")
        return v * UNIT_TO_KW[unit]
    if src == "evcc":
        return _evcc_value(cfg, spec, cache) * UNIT_TO_KW[(spec.get("unit") or "W").lower()]
    raise RuntimeError(f"Unbekannte Quelle '{src}'")


def _direction(kw, spec):
    d = spec.get("direction")
    if d == "positive":
        return max(kw, 0.0)
    if d == "negative":
        return max(-kw, 0.0)
    return kw


# ---------------------------------------------------------------- Abtastung (power / gated)
SAMPLED = ("power", "gated")


def _gate_on(cfg, gate):
    """Bedingungs-Sensor (z. B. boiler_hpactivity == "Hot Water"; equals oder not_equals, jeweils auch als Liste);
    Vergleich ohne Groß-/Kleinschreibung."""
    url = f"{cfg['home_assistant']['url'].rstrip('/')}/api/states/{gate['entity']}"
    st = str(http_json(url, headers=_ha_headers(cfg), timeout=15).get("state", "")).strip().lower()
    neg = "not_equals" in gate
    want = gate["not_equals"] if neg else gate["equals"]
    want = [str(w).strip().lower() for w in (want if isinstance(want, list) else [want])]
    if neg:  # "alles außer ...", aber nicht bei ausgefallenem Sensor
        return st not in want and st not in ("", "unknown", "unavailable")
    return st in want


def sample_power(cfg, db, now=None):
    """Alle ~30 s aufrufen. power: Leistung (Trapez) zu kWh integrieren.
    gated: Zähler-Zuwachs nur zählen, solange die Bedingung (gate) erfüllt ist."""
    chans = {n: s for n, s in (cfg.get("channels") or {}).items() if s.get("kind") in SAMPLED}
    if not chans:
        return "keine abzutastenden Kanäle"
    now = time.time() if now is None else now
    raw, cache, ok, errs = {}, {}, 0, []
    for name, spec in chans.items():
        try:
            if spec["kind"] == "power":
                key = (spec.get("source", "ha"), spec.get("entity") or spec.get("path"), spec.get("unit"))
                if key not in raw:
                    raw[key] = _read_power_kw(cfg, spec, cache)
                val = _direction(raw[key] * float(spec.get("factor", 1.0)), spec)
                gate = None
            else:
                val = read_channel(cfg, spec, cache)  # kumulierte kWh
                gate = _gate_on(cfg, spec["gate"])
        except Exception as e:
            errs.append(f"{name}: {e}")
            continue
        with _power_lock:
            st = _power.get(name)
            if st is None:
                with db.conn() as c:
                    r = c.execute("SELECT value FROM reading WHERE channel=?", (name,)).fetchone()
                st = _power[name] = {"cum": r["value"] if r else 0.0, "last": None, "hist": deque(maxlen=16)}
            last = st["last"]
            if last and 0 < now - last[0] <= 120:  # keine Integration über Ausfälle hinweg
                if gate is None:
                    st["cum"] += (last[1] + val) / 2.0 * (now - last[0]) / 3600.0
                elif gate or last[2]:
                    d = val - last[1]
                    st["cum"] += d if d >= 0 else val  # Zähler-Reset (z. B. Mitternacht): Neustart bei 0
            st["last"] = (now, val, gate)
            st["hist"].append((now, st["cum"]))
        ok += 1
    if ok == 0:
        raise RuntimeError("; ".join(errs))
    return f"{ok}/{len(chans)} Kanäle abgetastet" + (" – " + "; ".join(errs) if errs else "")


def _power_cum_at(name, t):
    """Kumulierte kWh zum Zeitpunkt t (lineare Interpolation zwischen den Abtastwerten)."""
    with _power_lock:
        hist = list(_power.get(name, {}).get("hist", ()))
    if not hist or t < hist[0][0]:
        return None
    for (t0, c0), (t1, c1) in zip(hist, hist[1:]):
        if t0 <= t <= t1:
            return c0 if t1 == t0 or t1 - t0 > 120 else c0 + (c1 - c0) * (t - t0) / (t1 - t0)
    return hist[-1][1] if t - hist[-1][0] <= 45 else None


# Mehr als das fließt in keinem Haushalt: größere Werte sind Zählersprünge (z. B. Zähler kurz 0, dann wieder Gesamtstand).
MAX_KW = 50.0
MAX_KW_BY_CHANNEL = {"ev": 22.0, "heating": 15.0, "heat_heater": 15.0, "dhw": 15.0, "dhw_heater": 15.0}


def limit_kwh(name, spec, seconds=Q):
    """Größter plausibler Wert für einen Zeitraum; je Kanal mit max_kw änderbar."""
    return float((spec or {}).get("max_kw") or MAX_KW_BY_CHANNEL.get(name, MAX_KW)) * seconds / 3600.0


def drop_implausible(cfg, db):
    """Bereits gespeicherte Zählersprünge entfernen."""
    removed = 0
    with db.conn() as c:
        for name, spec in (cfg.get("channels") or {}).items():
            removed += c.execute("DELETE FROM energy WHERE channel=? AND kwh>?", (name, limit_kwh(name, spec) + 1e-9)).rowcount
    if removed:
        log.warning("%d unplausible Viertelstundenwerte (Zählersprünge) entfernt", removed)
    return removed


# ---------------------------------------------------------------- Viertelstunden-Collector
def collect(cfg, db, now=None):
    """Einmal pro Viertelstunde aufrufen: liest alle Kanäle, schreibt kWh je Intervall."""
    channels = cfg.get("channels") or {}
    if not channels:
        raise RuntimeError("Keine channels konfiguriert")
    now = int(now or time.time())
    boundary = now - now % Q
    cache, ok, errs = {}, 0, []
    for name, spec in channels.items():
        kind = spec.get("kind", "counter")
        try:
            if kind in SAMPLED:
                v = _power_cum_at(name, boundary)
                if v is None:
                    raise RuntimeError("keine Abtastwerte um die Viertelstunde (Job 'power' läuft?)")
            else:
                v = read_channel(cfg, spec, cache)
        except Exception as e:  # einzelner Kanal darf andere nicht blockieren
            errs.append(f"{name}: {e}")
            continue
        with db.conn() as c:
            prev = c.execute("SELECT ts, value FROM reading WHERE channel=?", (name,)).fetchone()
            # Gesamtzähler meldet kurz 0 (Gerät nicht erreichbar): nicht speichern, sonst zählt danach der ganze Stand als Verbrauch.
            if prev and kind == "counter" and v <= 0 and prev["value"] > 1:
                errs.append(f"{name}: Zähler meldet 0 (vorher {prev['value']:.1f}), ignoriert")
                continue
            if prev:
                gap = (boundary - prev["ts"]) // Q
                if kind in SAMPLED and gap != 1:
                    pass  # Lücken bei Abtastung nicht raten: fehlt dann, Backfill kann stündlich auffüllen
                elif gap >= 1:
                    if v >= prev["value"] - 1e-9:
                        delta = v - prev["value"]
                    elif kind in ("session", "daily"):
                        delta = v  # neue Session hat bei 0 begonnen
                    else:
                        delta = None
                        log.warning("Zähler %s zurückgesetzt (%.3f -> %.3f), Intervall verworfen", name, prev["value"], v)
                    if delta is not None and delta > limit_kwh(name, spec, gap * Q):
                        log.warning("Zähler %s: Sprung um %.1f kWh unplausibel, Intervall verworfen", name, delta)
                        delta = None
                    if delta is not None:
                        per, res = delta / gap, ("q" if gap == 1 else "gap")
                        c.executemany("INSERT OR REPLACE INTO energy(ts, channel, kwh, res) VALUES(?,?,?,?)",
                                      [(prev["ts"] + i * Q, name, per, res) for i in range(gap)])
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
HEATER_BASE = {"heat_heater": "heating", "dhw_heater": "dhw"}  # Heizstab-Kanal -> zugehöriger Wärmepumpen-Kanal


def split_heater(cfg, db, names, hours):
    """Heizstab-Stundenwerte {ts: kWh} auf Heizung und Warmwasser aufteilen (für Zeiten ohne Messung mit Bedingung).
    Ist einer der Kanäle in der Stunde gemessen, bekommt der andere den Rest. Sonst Aufteilung nach Verbrauch von
    Heizung und Warmwasser in der Stunde, ersatzweise am selben Tag, ersatzweise alles Heizung."""
    tz = ZoneInfo(cfg["timezone"])
    day_of = lambda ts: datetime.fromtimestamp(ts, tz).date()
    chans = list(HEATER_BASE) + list(HEATER_BASE.values())
    by_h, by_d, measured = {}, {}, {}
    with db.conn() as c:
        rows = c.execute("SELECT ts, channel, kwh, res FROM energy WHERE channel IN (?,?,?,?)", chans).fetchall()
    for r in rows:
        h, ch = r["ts"] - r["ts"] % 3600, r["channel"]
        if ch in HEATER_BASE:
            if r["res"] == "q":
                m = measured.setdefault((h, ch), [0, 0.0])
                m[0] += 1
                m[1] += r["kwh"]
        else:
            by_h[(h, ch)] = by_h.get((h, ch), 0.0) + r["kwh"]
            k = (day_of(h), ch)
            by_d[k] = by_d.get(k, 0.0) + r["kwh"]
    out = []
    for h, kwh in hours.items():
        full = {ch: measured[(h, ch)][1] for ch in HEATER_BASE if measured.get((h, ch), (0,))[0] == 4}
        if "dhw_heater" in full:
            share = max(kwh - full["dhw_heater"], 0.0) / kwh if kwh > 0 else 0.0
        elif "heat_heater" in full:
            share = min(full["heat_heater"] / kwh, 1.0) if kwh > 0 else 0.0
        else:
            share = 1.0
            for src, key in ((by_h, h), (by_d, day_of(h))):
                a, b = src.get((key, "heating"), 0.0), src.get((key, "dhw"), 0.0)
                if a + b > 0.01:
                    share = a / (a + b)
                    break
        for name in names:
            v = kwh * (share if name == "heat_heater" else 1.0 - share)
            if v <= limit_kwh(name, cfg["channels"][name], 3600):
                out += [(h + i * Q, name, v / 4.0, "est") for i in range(4)]
    with db.conn() as c:
        before = c.total_changes
        c.executemany("INSERT OR IGNORE INTO energy(ts, channel, kwh, res) VALUES(?,?,?,?)", out)
        return c.total_changes - before


def backfill_ha(cfg, db):
    """Stundenwerte aus der HA-Statistik holen und gleichmäßig auf Viertelstunden verteilen.
    Zähler: Änderung je Stunde. Leistungssensoren: Stundenmittel × 1 h (innerhalb der Stunde wird
    Bezug/Einspeisung dabei saldiert, daher nur eine Näherung). Überschreibt nie vorhandene Werte."""
    from websockets.sync.client import connect  # lazy: nur hier gebraucht

    drop_implausible(cfg, db)

    ha = {n: s for n, s in (cfg.get("channels") or {}).items()
          if s.get("source", "ha") == "ha"}
    if not ha:
        return "keine HA-Kanäle"
    tz = ZoneInfo(cfg["timezone"])
    url = cfg["home_assistant"]["url"].rstrip("/").replace("https://", "wss://").replace("http://", "ws://")
    default_start = datetime.fromisoformat(str(cfg["start_date"])).replace(tzinfo=tz)
    # Kanäle können einen früheren Start haben (history_start), z. B. für den Solar-Jahresvergleich
    starts = {n: (datetime.fromisoformat(str(s["history_start"])).replace(tzinfo=tz) if s.get("history_start") else default_start)
              for n, s in ha.items()}
    end = datetime.now(tz).replace(minute=0, second=0, microsecond=0)  # nur volle Stunden
    ids = sorted({s["entity"] for s in ha.values()})
    inserted, msg_id = 0, [0]
    results, units = {}, {}  # results[start] = (res_count, res_power)
    with connect(f"{url}/api/websocket", open_timeout=15, max_size=256 * 1024 * 1024) as ws:
        json.loads(ws.recv())  # auth_required
        ws.send(json.dumps({"type": "auth", "access_token": cfg["home_assistant"]["token"]}))
        if json.loads(ws.recv()).get("type") != "auth_ok":
            raise RuntimeError("HA-Websocket: Authentifizierung fehlgeschlagen")

        def call(payload):
            msg_id[0] += 1
            ws.send(json.dumps({"id": msg_id[0], **payload}))
            while True:
                m = json.loads(ws.recv(timeout=300))
                if m.get("id") == msg_id[0]:
                    if not m.get("success", True):
                        raise RuntimeError(f"HA: {m.get('error')}")
                    return m["result"]

        meta = call({"type": "recorder/get_statistics_metadata", "statistic_ids": ids})
        units = {m["statistic_id"]: (m.get("statistics_unit_of_measurement") or "").lower() for m in meta}
        for st in sorted(set(starts.values())):
            grp = {n: s for n, s in ha.items() if starts[n] == st}
            gp = sorted({s["entity"] for s in grp.values() if s.get("kind") == "power"})
            gc = sorted({s["entity"] for s in grp.values() if s.get("kind") != "power"})
            common = {"start_time": st.isoformat(), "end_time": end.isoformat(), "period": "hour"}
            results[st] = (
                call({"type": "recorder/statistics_during_period", "statistic_ids": gc, "types": ["change"], **common}) if gc else {},
                call({"type": "recorder/statistics_during_period", "statistic_ids": gp, "types": ["mean"], **common}) if gp else {})

    def to_ts(s):
        return int(s / 1000) if isinstance(s, (int, float)) else int(datetime.fromisoformat(s).timestamp())

    for name, spec in ha.items():
        if spec.get("kind") == "gated":
            continue  # Historie der Bedingung fehlt: Aufteilung wird unten geschätzt
        eid, power = spec["entity"], spec.get("kind") == "power"
        res_count, res_power = results[starts[name]]
        rows = (res_power if power else res_count).get(eid, [])
        unit = units.get(eid, "")
        f = float(spec.get("factor", 1.0)) * (UNIT_TO_KW.get(unit or "w", 0.001) if power else UNIT_TO_KWH.get(unit or "kwh", 1.0))
        out = []
        for r in rows:
            val = r.get("mean" if power else "change")
            if val is None:
                continue
            kwh = (_direction(float(val) * f, spec) if power else max(float(val), 0.0) * f)  # kW × 1 h = kWh
            if kwh > limit_kwh(name, spec, 3600):
                log.warning("Statistik %s: %.1f kWh in einer Stunde unplausibel, ignoriert", name, kwh)
                continue
            ts = to_ts(r["start"])
            out += [(ts + i * Q, name, kwh / 4.0, "h") for i in range(4)]
        with db.conn() as c:
            before = c.total_changes
            c.executemany("INSERT OR IGNORE INTO energy(ts, channel, kwh, res) VALUES(?,?,?,?)", out)
            inserted += c.total_changes - before
    msg = f"{inserted} Viertelstunden aus HA-Stundenstatistik ergänzt"
    by_entity = {}
    for name, spec in ha.items():
        if spec.get("kind") == "gated" and name in HEATER_BASE:
            by_entity.setdefault(spec["entity"], []).append(name)
    for eid, names in by_entity.items():
        hours = {}
        for name in names:
            f = float(ha[name].get("factor", 1.0)) * UNIT_TO_KWH.get(units.get(eid) or "kwh", 1.0)
            for r in results[starts[name]][0].get(eid, []):
                if r.get("change") is not None:
                    hours[to_ts(r["start"])] = max(float(r["change"]), 0.0) * f
        if hours:
            msg += f"; Heizstab: {split_heater(cfg, db, names, hours)} Viertelstunden geschätzt aufgeteilt"
        else:
            msg += f"; Heizstab: keine Langzeitstatistik für {eid}"
    return msg
