"""Kostenvergleich Octopus vs. Tibber auf Viertelstundenbasis.

Szenarien
  octopus     Octopus, Verbrauch exakt wie gemessen
  tibber      Tibber, Verbrauch exakt wie gemessen (konservativ, ohne Verhaltensänderung)
  tibber_ev   Tibber optimiert: Netz-Ladeenergie des Autos in die günstigsten Nacht-Viertelstunden und
              (falls Kanal "dhw" vorhanden) der Warmwasser-Block in die günstigste Stunde des Fensters
  octopus_ev  Octopus optimiert: gleiche Verschiebungen (fairer Gegenwert; Octopus hat ebenfalls günstige Zonen)

Nicht enthalten: Batterie-Arbitrage, Haushaltsgeräte, Heizbetrieb der Wärmepumpe.
"""
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, time as dtime, timedelta

Q = 900
SCEN_LABELS = {
    "octopus": "Octopus (Ist)",
    "tibber": "Tibber (gleicher Verbrauch)",
    "tibber_ev": "Tibber optimiert",
    "octopus_ev": "Octopus optimiert",
}


def _mins(s):
    """Uhrzeit -> Minuten seit Mitternacht. Akzeptiert "20:00", "7:30", "20" (volle Stunde) und Zahlen
    (<= 24 = Stunden; größere Zahlen = Minuten, so liest YAML ein unquotiertes 20:00)."""
    if isinstance(s, int):
        return s * 60 if s <= 24 else s
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*", str(s))
    if not m:
        raise ValueError(f"Ungültige Uhrzeit {s!r} – erwartet HH:MM, z. B. \"20:00\"")
    return int(m.group(1)) * 60 + int(m.group(2) or 0)


def parse_window(v, name="Zeitfenster"):
    """Zeitfenster als ["20:00", "07:00"], "20:00-07:00" oder "ganztags" -> (von_min, bis_min).
    Gleiche Start- und Endzeit (z. B. ["00:00", "00:00"]) bedeutet ganztags."""
    if isinstance(v, str):
        if v.strip().lower() in ("ganztags", "ganztag", "all", "24h"):
            return 0, 0
        parts = re.split(r"\s*[-–—,]\s*", v.strip())
    else:
        parts = list(v)
    if len(parts) != 2:
        raise ValueError(f"{name}: erwartet zwei Uhrzeiten wie [\"20:00\", \"07:00\"] oder \"ganztags\", gefunden: {v!r}")
    return _mins(parts[0]), _mins(parts[1])


def _in_window(minute, a, b):
    return (a <= minute < b) if a < b else (minute >= a or minute < b)


def _groups(recs, a, b):
    """Gruppiert Viertelstunden im lokalen Zeitfenster [a, b) je Nacht bzw. Tag."""
    out = defaultdict(list)
    for r in recs:
        if _in_window(r["loc"].hour * 60 + r["loc"].minute, a, b):
            key = (r["loc"] - timedelta(hours=12)).date() if a > b else r["loc"].date()
            out[key].append(r)
    return out.values()


def _shift_ev(slots, cur, price_key, max_kwh):
    """Verteilt die EV-Netzenergie einer Nacht auf die billigsten Viertelstunden.
    Liefert {ts: neuer_import}, bewegte kWh."""
    total = sum(s["ev_grid"] for s in slots)
    if total <= 0:
        return {}, 0.0
    cap = max(max_kwh, max(s["ev_grid"] for s in slots))
    remain, alloc = total, {}
    for s in sorted(slots, key=lambda s: (s[price_key], s["ts"])):
        take = min(cap, remain)
        alloc[s["ts"]] = take
        remain -= take
        if remain <= 1e-12:
            break
    new, moved = {}, 0.0
    for s in slots:
        a = alloc.get(s["ts"], 0.0)
        new[s["ts"]] = cur[s["ts"]] - s["ev_grid"] + a
        moved += abs(a - s["ev_grid"])
    return new, moved / 2.0


def _shift_block(slots, cur, price_key, n, profile, field="dhw_grid"):
    """Legt die Tagesenergie (z. B. Warmwasser) als zusammenhängenden Block von n Viertelstunden
    auf den günstigsten Startzeitpunkt im Fenster (bei Gleichstand der früheste).
    profile: Anteile je Viertelstunde im Block (Summe 1) – Warmwasser verbraucht progressiv, nicht linear."""
    total = sum(s[field] for s in slots)
    if total <= 0 or len(slots) < n:
        return {}, 0.0
    slots = sorted(slots, key=lambda s: s["ts"])
    best = None
    for i in range(len(slots) - n + 1):
        blk = slots[i:i + n]
        if blk[-1]["ts"] - blk[0]["ts"] != (n - 1) * Q:  # Lücke in den Daten
            continue
        cost = sum(b[price_key] * w for b, w in zip(blk, profile))
        if best is None or cost < best[0] - 1e-9:
            best = (cost, i)
    if best is None:
        return {}, 0.0
    ids = {s["ts"] for s in slots[best[1]:best[1] + n]}
    new, moved = {}, 0.0
    pos = {s["ts"]: j for j, s in enumerate(slots[best[1]:best[1] + n])}
    for s in slots:
        a = total * profile[pos[s["ts"]]] if s["ts"] in ids else 0.0
        new[s["ts"]] = cur[s["ts"]] - s[field] + a
        moved += abs(a - s[field])
    return new, moved / 2.0


def _learn_profile(groups, n):
    """Typischer Verlauf einer Warmwasser-Bereitung: je Tag ab der ersten Viertelstunde mit Verbrauch n Werte,
    normiert und gemittelt. Gibt None zurück, wenn zu wenige brauchbare Tage vorliegen."""
    vecs = []
    for g in groups:
        g = sorted(g, key=lambda s: s["ts"])
        vals = [s["dhw_grid"] for s in g]
        i = next((k for k, v in enumerate(vals) if v > 0.02), None)
        if i is None or g[min(i + n, len(g)) - 1]["ts"] - g[i]["ts"] > (n - 1) * Q:
            continue
        v = (vals[i:i + n] + [0.0] * n)[:n]
        tot = sum(v)
        if tot > 0 and sum(1 for x in v if x > 0.02) >= 2:
            vecs.append([x / tot for x in v])
    if len(vecs) < 5:
        return None
    avg = [statistics.fmean(c) for c in zip(*vecs)]
    s = sum(avg)
    return [x / s for x in avg]


def _pct(vals, p):
    if not vals:
        return None
    v = sorted(vals)
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def compute(cfg, db, tariffs, d_from=None, d_to=None):
    tz = tariffs.tz
    ch = {"imp": "grid_import", "exp": "grid_export", "ev": "ev", "dhw": "dhw", "dhwh": "dhw_heater"}
    ts0 = int(datetime.combine(d_from, dtime.min, tz).timestamp()) if d_from else 0
    ts1 = int(datetime.combine(d_to + timedelta(days=1), dtime.min, tz).timestamp()) if d_to else 2 ** 40

    with db.conn() as c:
        rows = c.execute("SELECT ts, channel, kwh, res FROM energy WHERE ts>=? AND ts<? AND channel IN (?,?,?,?,?)",
                         (ts0, ts1, *ch.values())).fetchall()
        spot = {r["ts"]: r["eur_mwh"] for r in c.execute("SELECT ts, eur_mwh FROM spot WHERE ts>=? AND ts<?", (ts0, ts1))}
        api = {r["ts"]: r["total_ct"] for r in c.execute("SELECT ts, total_ct FROM tibber WHERE ts>=? AND ts<?", (ts0, ts1))}

    inv = {v: k for k, v in ch.items()}
    data, res_count = defaultdict(dict), defaultdict(int)
    for r in rows:
        k = inv[r["channel"]]
        data[r["ts"]][k] = r["kwh"]
        if k == "imp":
            res_count[r["res"]] += 1
    for d in data.values():  # Warmwasser = WP-Anteil + Heizstab-Anteil (nur während Warmwasserbetrieb)
        if "dhwh" in d:
            d["dhw"] = d.get("dhw", 0.0) + d["dhwh"]
    has_ev = any("ev" in d for d in data.values())
    has_dhw = any("dhw" in d for d in data.values())

    w0, w1 = parse_window(cfg["ev"]["shift_window"], "ev.shift_window")
    max_kwh = float(cfg["ev"]["max_kw"]) * Q / 3600.0
    d0, d1 = parse_window(cfg["dhw"]["window"], "dhw.window")
    dhw_n = max(1, round(float(cfg["dhw"]["duration_min"]) / 15))

    recs, missing_price, missing_spot_ts = [], 0, 0
    for ts in sorted(data):
        d = data[ts]
        if "imp" not in d:
            continue
        pt = tariffs.tibber_ct(ts, spot.get(ts), api.get(ts))
        if pt is None:
            missing_price += 1
            continue
        loc = tariffs.local(ts)
        imp = max(d["imp"], 0.0)
        ev_g = min(max(d.get("ev", 0.0), 0.0), imp) if has_ev else 0.0
        recs.append({
            "ts": ts, "loc": loc, "imp": imp, "exp": max(d.get("exp", 0.0), 0.0),
            "ev_grid": ev_g,
            "dhw_grid": min(max(d.get("dhw", 0.0), 0.0), max(imp - ev_g, 0.0)) if has_dhw else 0.0,
            "po": tariffs.octopus_ct(ts), "pt": pt, "fi_t": tariffs.tibber_feed_in_ct(spot.get(ts)),
            "api": ts in api,
        })

    # --- Verschiebungen (Auto in der Nacht, Warmwasser-Block am Tag) ---
    ev_groups = list(_groups(recs, w0, w1)) if has_ev else []
    dhw_groups = list(_groups(recs, d0, d1)) if has_dhw else []

    def shift_all(price_key, ev, dhw):
        cur = {r["ts"]: r["imp"] for r in recs}
        moved = {"ev": 0.0, "dhw": 0.0}
        if ev:
            for g in ev_groups:
                new, mv = _shift_ev(g, cur, price_key, max_kwh)
                cur.update(new)
                moved["ev"] += mv
        if dhw:
            for g in dhw_groups:
                new, mv = _shift_block(g, cur, price_key, dhw_n, dhw_profile)
                cur.update(new)
                moved["dhw"] += mv
        return cur, moved

    dhw_profile, dhw_profile_src = [1.0 / dhw_n] * dhw_n, "linear"
    cfg_prof = cfg["dhw"].get("profile", "auto")
    if isinstance(cfg_prof, list) and cfg_prof:
        s_ = float(sum(cfg_prof))
        dhw_profile = ([float(x) / s_ for x in cfg_prof] + [0.0] * dhw_n)[:dhw_n] if s_ > 0 else dhw_profile
        dhw_profile_src = "konfiguriert"
    elif cfg_prof == "auto" and has_dhw:
        learned = _learn_profile(dhw_groups, dhw_n)
        if learned:
            dhw_profile, dhw_profile_src = learned, "aus Messdaten gelernt"
    optimized = has_ev or has_dhw
    imp_t_all, mv_t = shift_all("pt", True, True)
    imp_o_all, _ = shift_all("po", True, True)
    imp_t_ev, _ = shift_all("pt", True, False)
    imp_t_dhw, _ = shift_all("pt", False, True)
    moved_kwh, dhw_moved_kwh = mv_t["ev"], mv_t["dhw"]
    sav = {"ev": 0.0, "dhw": 0.0}  # Ersparnis bei Tibber durch jede Verschiebung allein (€)

    fi_o = tariffs.oct_feed_in
    scen_ids = ["octopus", "tibber"] + (["tibber_ev", "octopus_ev"] if optimized else [])
    zero = lambda: {s: 0.0 for s in scen_ids} | {"imp": 0.0, "q": 0}
    tot, daily, monthly = zero(), defaultdict(zero), defaultdict(zero)
    prof = [{"pt": [], "imp": 0.0, "n": 0} for _ in range(96)]
    exp_kwh = ev_kwh = dhw_kwh = spot_w = tib_w = 0.0
    above_oct_max = 0.0
    oct_max = max(tariffs.oct_q)

    for r in recs:
        imp, exp = r["imp"], r["exp"]
        c = {
            "octopus": imp * r["po"] - exp * fi_o,
            "tibber": imp * r["pt"] - exp * r["fi_t"],
        }
        if optimized:
            c["tibber_ev"] = imp_t_all[r["ts"]] * r["pt"] - exp * r["fi_t"]
            c["octopus_ev"] = imp_o_all[r["ts"]] * r["po"] - exp * fi_o
            sav["ev"] += (imp - imp_t_ev[r["ts"]]) * r["pt"] / 100.0
            sav["dhw"] += (imp - imp_t_dhw[r["ts"]]) * r["pt"] / 100.0
        day, mon = r["loc"].date().isoformat(), r["loc"].strftime("%Y-%m")
        for acc in (tot, daily[day], monthly[mon]):
            for s in scen_ids:
                acc[s] += c[s] / 100.0
            acc["imp"] += imp
            acc["q"] += 1
        exp_kwh += exp
        ev_kwh += r["ev_grid"]
        dhw_kwh += r["dhw_grid"]
        tib_w += imp * r["pt"]
        if imp > 0 and r["pt"] > oct_max:
            above_oct_max += imp
        i = (r["loc"].hour * 60 + r["loc"].minute) // 15
        prof[i]["pt"].append(r["pt"])
        prof[i]["imp"] += imp
        prof[i]["n"] += 1

    days_equiv = tot["q"] / 96.0
    fee_o = float(cfg["octopus"]["base_fee_eur_month"]) * 12 / 365.0
    fee_t = float(cfg["tibber"]["base_fee_eur_month"]) * 12 / 365.0
    fee_of = lambda s, dq: (fee_o if s.startswith("octopus") else fee_t) * dq / 96.0

    scenarios = {}
    for s in scen_ids:
        fees = fee_of(s, tot["q"])
        scenarios[s] = {"label": SCEN_LABELS[s], "energy_eur": tot[s], "fees_eur": fees, "total_eur": tot[s] + fees,
                        "avg_ct_per_kwh": (tot[s] + fees) / tot["imp"] * 100 if tot["imp"] else None}

    def delta(a, b):
        if a not in scenarios or b not in scenarios:
            return None
        d = scenarios[a]["total_eur"] - scenarios[b]["total_eur"]
        base = scenarios[b]["total_eur"]
        return {"eur": d, "pct": d / base * 100 if base else None, "a": a, "b": b}

    deltas = {
        "asis": delta("tibber", "octopus"),            # nichts ändern
        "switch": delta("tibber_ev", "octopus"),       # wechseln + Auto verschieben vs. heute
        "fair": delta("tibber_ev", "octopus_ev"),      # beide mit Verschiebung
    }

    def series(d, with_fees):
        out = []
        for k in sorted(d):
            a = d[k]
            row = {"key": k, "import_kwh": a["imp"], "days": a["q"] / 96.0}
            for s in scen_ids:
                row[s] = a[s] + (fee_of(s, a["q"]) if with_fees else 0.0)
            out.append(row)
        return out

    daily_l, monthly_l = series(daily, False), series(monthly, True)
    key = "tibber_ev" if optimized else "tibber"
    ref = "octopus"
    full = [r for r in daily_l if r["days"] > 0.9]  # nur (fast) vollständige Tage für Risiko-Kennzahlen
    dd = [(r["key"], r[key] - r[ref]) for r in full]
    risk = {"compare": f"{key} vs {ref}", "days": len(dd)}
    if dd:
        vals = [v for _, v in dd]
        risk.update({
            "share_days_tibber_cheaper": sum(1 for v in vals if v < 0) / len(vals),
            "best_day": min(dd, key=lambda x: x[1]), "worst_day": max(dd, key=lambda x: x[1]),
            "p10_eur": _pct(vals, 0.1), "p90_eur": _pct(vals, 0.9),
            "share_kwh_above_octopus_max": above_oct_max / tot["imp"] if tot["imp"] else 0.0,
            "octopus_max_ct": oct_max,
            "max_tibber_ct": max((r["pt"] for r in recs), default=None),
        })

    profile = []
    for i, p in enumerate(prof):
        profile.append({
            "t": f"{i // 4:02d}:{(i % 4) * 15:02d}", "octopus": tariffs.oct_q[i],
            "tibber_avg": statistics.fmean(p["pt"]) if p["pt"] else None,
            "tibber_p10": _pct(p["pt"], 0.1), "tibber_p90": _pct(p["pt"], 0.9),
            "import_kwh_avg": p["imp"] / (p["n"]) if p["n"] else None,
        })

    spot_vals = [spot[r["ts"]] / 10.0 for r in recs if r["ts"] in spot]
    return {
        "range": {"from": (min(r["loc"].date() for r in recs).isoformat() if recs else None),
                  "to": (max(r["loc"].date() for r in recs).isoformat() if recs else None),
                  "days_equiv": days_equiv, "quarters": tot["q"]},
        "has_ev": has_ev, "has_dhw": has_dhw, "optimized": optimized,
        "breakdown": {"ev_eur": sav["ev"], "dhw_eur": sav["dhw"]},
        "dhw_profile": {"shares": dhw_profile, "source": dhw_profile_src},
        "scenarios": scenarios, "deltas": deltas,
        "fee_per_day": {"octopus": fee_o, "tibber": fee_t},
        "kpi": {
            "import_kwh": tot["imp"], "export_kwh": exp_kwh, "ev_grid_kwh": ev_kwh, "ev_moved_kwh": moved_kwh,
            "dhw_grid_kwh": dhw_kwh, "dhw_moved_kwh": dhw_moved_kwh,
            "tibber_avg_ct_weighted": tib_w / tot["imp"] if tot["imp"] else None,
            "octopus_avg_ct_weighted": (sum(r["imp"] * r["po"] for r in recs) / tot["imp"]) if tot["imp"] else None,
            "spot_avg_ct": statistics.fmean(spot_vals) if spot_vals else None,
            "quarters_modelled": sum(1 for r in recs if not r["api"]),
            "quarters_with_tibber_api": sum(1 for r in recs if r["api"]),
        },
        "daily": daily_l, "monthly": monthly_l, "profile": profile, "risk": risk,
        "coverage": {"missing_price_quarters": missing_price, "res": dict(res_count)},
    }


def status(cfg, db, tariffs, runner_jobs=()):
    tz = tariffs.tz
    fmt = lambda ts: datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M") if ts else None
    with db.conn() as c:
        one = lambda q, *a: c.execute(q, a).fetchone()
        imp = one("SELECT COUNT(*) n, MIN(ts) a, MAX(ts) b FROM energy WHERE channel='grid_import'")
        sp = one("SELECT COUNT(*) n, MIN(ts) a, MAX(ts) b FROM spot")
        tb = one("SELECT COUNT(*) n, MIN(ts) a, MAX(ts) b FROM tibber")
        chans = [dict(r) for r in c.execute("SELECT channel, COUNT(*) n, MAX(ts) last FROM energy GROUP BY channel")]
    jobs = {n: db.kv_get(f"job:{n}") for n in runner_jobs}
    cal = db.kv_get("tibber_calib")
    warns = []
    if not cfg.get("_exists"):
        warns.append(f"Keine Konfigurationsdatei gefunden ({cfg['_path']}) – es gelten nur Standardwerte.")
    if not cfg.get("channels"):
        warns.append("Keine Zähler-Kanäle konfiguriert (channels:) – es werden keine Verbrauchsdaten gesammelt.")
    elif "grid_import" not in cfg["channels"]:
        warns.append("Kanal 'grid_import' fehlt in der Konfiguration.")
    if not cfg["tibber"]["token"]:
        warns.append("Kein Tibber-Token: Tibber-Preise werden nur aus Börsenpreisen mit Standard-Aufschlag modelliert.")
    if imp["n"] == 0:
        warns.append("Noch keine Netzbezugs-Daten in der Datenbank.")
    if sp["n"] == 0:
        warns.append("Noch keine Börsenpreise – der Preis-Job läuft beim Start und danach alle 3 Stunden.")
    if not cal:
        warns.append(f"Tibber-Aufschlag noch nicht kalibriert (Standardwert {cfg['tibber']['offset_ct_gross']} ct/kWh). "
                     "Die Kalibrierung geschieht automatisch, sobald Tibber-Preise und Börsenpreise vorliegen.")
    if cfg["octopus"]["base_fee_eur_month"] == 0 and cfg["tibber"]["base_fee_eur_month"] == 0:
        warns.append("Grundgebühren sind beide 0 – Vergleich enthält nur Arbeitspreise.")
    for n, j in jobs.items():
        if j and not j["ok"]:
            warns.append(f"Job '{n}' zuletzt fehlgeschlagen: {j['msg']}")
    return {
        "energy_grid_import": {"quarters": imp["n"], "from": fmt(imp["a"]), "to": fmt(imp["b"])},
        "spot": {"quarters": sp["n"], "from": fmt(sp["a"]), "to": fmt(sp["b"])},
        "tibber_api": {"quarters": tb["n"], "from": fmt(tb["a"]), "to": fmt(tb["b"])},
        "channels": [{"channel": r["channel"], "quarters": r["n"], "last": fmt(r["last"])} for r in chans],
        "calibration": cal, "calibration_used": tariffs._offset, "jobs": jobs, "warnings": warns,
        "now": fmt(int(datetime.now(tz).timestamp())),
    }
