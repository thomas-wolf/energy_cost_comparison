"""Kostenvergleich Octopus vs. Tibber auf Viertelstundenbasis.

Szenarien
  octopus     Octopus, Verbrauch exakt wie gemessen
  tibber      Tibber, Verbrauch exakt wie gemessen (konservativ, ohne Verhaltensänderung)
  tibber_ev   Tibber optimiert: Netz-Ladeenergie des Autos in die günstigsten Nacht-Viertelstunden und
              (falls Kanal "dhw" vorhanden) der Warmwasser-Block in die günstigste Stunde des Fensters
  octopus_ev  Octopus optimiert: gleiche Verschiebungen (fairer Gegenwert; Octopus hat ebenfalls günstige Zonen)

Beide optimierten Szenarien enthalten außerdem Batterie-Arbitrage (Netzladung bei günstigem, Entladung bei
teurem Preis; siehe battery.py), sofern config battery.enabled gesetzt ist.

Nicht enthalten: Haushaltsgeräte, Heizbetrieb der Wärmepumpe.
"""
import calendar
import re
import statistics
import time
from collections import defaultdict
from datetime import date, datetime, time as dtime, timedelta

from . import battery, meters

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


def _balance_days(data, tariffs):
    """Tagesbilanz: Auto + Heizung + Warmwasser können zusammen nicht mehr verbrauchen als das ganze Haus
    (Netzbezug + PV - Einspeisung). Überschreiten sie das an einem Tag, werden sie an diesem Tag anteilig gekürzt.
    Je Tag statt je Viertelstunde, weil Zähler zeitversetzt melden. Nur Tage mit durchgehend gemessener PV.
    Rückgabe: {Tag: gekürzte kWh}."""
    days = defaultdict(list)
    for ts, d in data.items():
        if "imp" in d:
            days[tariffs.local(ts).date()].append(d)
    cut = defaultdict(float)
    for day, ds in days.items():
        if any("pv" not in d for d in ds):
            continue
        total = sum(d["imp"] for d in ds) + max(sum(d["pv"] - d.get("exp", 0.0) for d in ds), 0.0)
        dev = sum(d.get(k, 0.0) for d in ds for k in ("ev", "dhw", "heat"))
        if dev <= total + 1e-9:
            continue
        for d in ds:
            for k in ("ev", "dhw", "heat"):
                if k in d:
                    d[k] *= total / dev
        cut[day] += dev - total
    return cut


def compute(cfg, db, tariffs, d_from=None, d_to=None):
    tz = tariffs.tz
    ch = {"imp": "grid_import", "exp": "grid_export", "ev": "ev", "dhw": "dhw", "dhwh": "dhw_heater",
          "heat": "heating", "heath": "heat_heater", "pv": "pv_production"}
    ts0 = int(datetime.combine(d_from, dtime.min, tz).timestamp()) if d_from else 0
    ts1 = int(datetime.combine(d_to + timedelta(days=1), dtime.min, tz).timestamp()) if d_to else 2 ** 40

    with db.conn() as c:
        rows = c.execute("SELECT ts, channel, kwh, res FROM energy WHERE ts>=? AND ts<? AND channel IN (%s)" % ",".join("?" * len(ch)),
                         (ts0, ts1, *ch.values())).fetchall()
        spot = {r["ts"]: r["eur_mwh"] for r in c.execute("SELECT ts, eur_mwh FROM spot WHERE ts>=? AND ts<?", (ts0, ts1))}
        api = {r["ts"]: r["total_ct"] for r in c.execute("SELECT ts, total_ct FROM tibber WHERE ts>=? AND ts<?", (ts0, ts1))}

    # Zählersprünge nie mitrechnen, auch wenn sie (noch) in der Datenbank stehen
    limits = {n: meters.limit_kwh(n, (cfg.get("channels") or {}).get(n)) + 1e-9 for n in ch.values()}
    rows = [r for r in rows if r["kwh"] <= limits[r["channel"]]]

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
    for d in data.values():  # Heizung = WP-Anteil + Heizstab-Anteil (nur während Heizbetrieb, falls Kanal vorhanden)
        if "heath" in d:
            d["heat"] = d.get("heat", 0.0) + d["heath"]
    balanced = _balance_days(data, tariffs)
    has_heat = any("heat" in d for d in data.values())
    has_pv = any("pv" in d for d in data.values())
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
        dhw_g = min(max(d.get("dhw", 0.0), 0.0), max(imp - ev_g, 0.0)) if has_dhw else 0.0
        heat_g = min(max(d.get("heat", 0.0), 0.0), max(imp - ev_g - dhw_g, 0.0)) if has_heat else 0.0
        recs.append({
            "ts": ts, "loc": loc, "imp": imp, "exp": max(d.get("exp", 0.0), 0.0),
            "ev_grid": ev_g, "heat_grid": heat_g,
            "pv": max(d.get("pv", 0.0), 0.0), "ev_tot": max(d.get("ev", 0.0), 0.0),
            "dhw_tot": max(d.get("dhw", 0.0), 0.0), "heat_tot": max(d.get("heat", 0.0), 0.0),
            "dhw_grid": dhw_g,
            "po": tariffs.octopus_ct(ts), "pt": pt, "fi_t": tariffs.tibber_feed_in_ct(spot.get(ts)),
            "api": ts in api,
        })

    # --- Verschiebungen (Auto in der Nacht, Warmwasser-Block am Tag) ---
    ev_groups = list(_groups(recs, w0, w1)) if has_ev else []
    dhw_groups = list(_groups(recs, d0, d1)) if has_dhw else []

    bcfg = cfg.get("battery") or {}
    bat_on = bool(bcfg.get("enabled", True)) and float(bcfg.get("capacity_kwh", 0) or 0) > 0
    bat_days = []  # je Tag: (Stunden-Gruppen, nutzbare Kapazität)
    if bat_on:
        usable = float(bcfg["capacity_kwh"]) * float(bcfg.get("usable_share", 0.9))
        by_day = defaultdict(list)
        for r in recs:
            by_day[r["loc"].date()].append(r)
        for day, rs in sorted(by_day.items()):
            hrs = defaultdict(list)
            for r in rs:
                hrs[r["ts"] // 3600].append(r)
            exp_day = sum(r["exp"] for r in rs)
            free = max(0.0, usable - exp_day) if bcfg.get("pv_reduces_capacity", True) else usable
            bat_days.append(([hrs[k] for k in sorted(hrs)], free))

    def apply_battery(price_key, cur, moved):
        for hrs, free in bat_days:
            hp = []
            for h in hrs:
                imps = [cur[r["ts"]] for r in h]
                tot = sum(imps)
                p_in = statistics.fmean(r[price_key] for r in h)
                p_out = sum(i * r[price_key] for i, r in zip(imps, h)) / tot if tot > 0 else p_in
                hp.append((p_in, p_out, tot))
            delta, _ = battery.plan_day(hp, free, bcfg.get("max_kw", 5.0), bcfg.get("round_trip_eff", 1.0),
                                        bcfg.get("wear_ct_per_kwh", 0.0))
            for h, d, (_, _, tot) in zip(hrs, delta, hp):
                if d > 1e-9:
                    for r in h:
                        cur[r["ts"]] += d / len(h)
                elif d < -1e-9 and tot > 0:
                    for r in h:
                        cur[r["ts"]] += d * cur[r["ts"]] / tot
                    moved["bat"] += -d

    def shift_all(price_key, ev, dhw, bat=False):
        cur = {r["ts"]: r["imp"] for r in recs}
        moved = {"ev": 0.0, "dhw": 0.0, "bat": 0.0}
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
        if bat and bat_days:
            apply_battery(price_key, cur, moved)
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
    optimized = has_ev or has_dhw or bat_on
    imp_t_all, mv_t = shift_all("pt", True, True, bat_on)
    imp_o_all, mv_o = shift_all("po", True, True, bat_on)
    imp_t_ev, _ = shift_all("pt", True, False)
    imp_t_dhw, _ = shift_all("pt", False, True)
    imp_t_bat, mv_tb = shift_all("pt", False, False, True) if bat_on else (None, mv_t)
    imp_o_bat, mv_ob = shift_all("po", False, False, True) if bat_on else (None, mv_o)
    moved_kwh, dhw_moved_kwh = mv_t["ev"], mv_t["dhw"]
    sav = {"ev": 0.0, "dhw": 0.0, "bat": 0.0, "bat_o": 0.0}  # Ersparnis durch jede Maßnahme allein (€)

    fi_o = tariffs.oct_feed_in
    scen_ids = ["octopus", "tibber"] + (["tibber_ev", "octopus_ev"] if optimized else [])
    zero = lambda: {s: 0.0 for s in scen_ids} | {"imp": 0.0, "q": 0}
    tot, daily, monthly = zero(), defaultdict(zero), defaultdict(zero)
    prof = [{"pt": [], "imp": 0.0, "n": 0} for _ in range(96)]
    exp_kwh = ev_kwh = dhw_kwh = spot_w = tib_w = 0.0
    above_oct_max = 0.0
    oct_max = max(tariffs.oct_q)
    cons = {k: {"kwh": 0.0, "o": 0.0, "t": 0.0} for k in ("ev", "dhw", "heat", "rest", "exp")}
    zs = lambda: {"q": 0, "cut": 0.0, "pv": 0.0, "exp": 0.0, "imp": 0.0, "ev": 0.0, "dhw": 0.0, "heat": 0.0,
                  "imp_o": 0.0, "imp_t": 0.0, "pv_fit": 0.0, "exp_fit": 0.0,
                  # Überschuss-Modell: PV für Heizung nur aus dem, was Haus, Auto und Warmwasser übrig lassen (tageweise gerechnet)
                  "b_heat_pv": 0.0, "b_ev_pv": 0.0, "b_dhw_pv": 0.0, "b_rest_pv": 0.0, "b_heat_pv_fit": 0.0, "b_dhw_pv_fit": 0.0,
                  "b_heat_o": 0.0, "b_heat_t": 0.0, "b_ev_o": 0.0, "b_ev_t": 0.0,
                  "b_dhw_o": 0.0, "b_dhw_t": 0.0, "b_rest_o": 0.0, "b_rest_t": 0.0}
    sol = defaultdict(zs)
    sold = defaultdict(lambda: defaultdict(float))  # je Tag: Summen für das Überschuss-Modell
    hs = cfg.get("heating_season") or {}
    hs_a, hs_e = int(hs.get("start_month", 9)), int(hs.get("end_month", 5))

    def season_key(dt):
        """Heizsaison als 'S<Startjahr>' (z. B. S2025 = Sep 2025 bis Mai 2026); None außerhalb der Saison."""
        m = dt.month
        if hs_a <= hs_e:
            return f"S{dt.year}" if hs_a <= m <= hs_e else None
        if m >= hs_a:
            return f"S{dt.year}"
        return f"S{dt.year - 1}" if m <= hs_e else None
    intra = []  # Viertelstundenreihe, nur für Einzeltage (Tagesansicht)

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
            if bat_on:
                sav["bat"] += (imp - imp_t_bat[r["ts"]]) * r["pt"] / 100.0
                sav["bat_o"] += (imp - imp_o_bat[r["ts"]]) * r["po"] / 100.0
        day, mon = r["loc"].date().isoformat(), r["loc"].strftime("%Y-%m")
        intra.append((r, c))
        for acc in (tot, daily[day], monthly[mon]):
            for s in scen_ids:
                acc[s] += c[s] / 100.0
            acc["imp"] += imp
            acc["q"] += 1
        rest = max(imp - r["ev_grid"] - r["dhw_grid"] - r["heat_grid"], 0.0)
        for k, kwh in (("ev", r["ev_grid"]), ("dhw", r["dhw_grid"]), ("heat", r["heat_grid"]), ("rest", rest)):
            cons[k]["kwh"] += kwh
            cons[k]["o"] += kwh * r["po"] / 100.0
            cons[k]["t"] += kwh * r["pt"] / 100.0
        if has_pv:
            sk = season_key(r["loc"])
            for acc in [sol[r["loc"].strftime("%Y-%m")], sol["_all"]] + ([sol[sk]] if sk else []):
                acc["q"] += 1
                acc["pv"] += r["pv"]
                acc["exp"] += exp
                acc["imp"] += imp
                acc["ev"] += r["ev_tot"]
                acc["dhw"] += r["dhw_tot"]
                acc["heat"] += r["heat_tot"]
                acc["imp_o"] += imp * r["po"]
                acc["imp_t"] += imp * r["pt"]
                acc["pv_fit"] += r["pv"] * r["fi_t"]
                acc["exp_fit"] += exp * r["fi_t"]
            dd_ = sold[day]
            dd_["mon"], dd_["sk"] = r["loc"].strftime("%Y-%m"), sk
            self_q = max(r["pv"] - exp, 0.0)
            dd_["pv"] += r["pv"]; dd_["exp"] += exp; dd_["imp"] += imp
            dd_["pv_fit"] += r["pv"] * r["fi_t"]
            for k_, tot_ in (("ev", r["ev_tot"]), ("dhw", r["dhw_tot"]), ("heat", r["heat_tot"])):
                dd_[k_] += tot_
                dd_[k_ + "_o"] += tot_ * r["po"]
                dd_[k_ + "_t"] += tot_ * r["pt"]
            dd_["tot_o"] += (imp + self_q) * r["po"]
            dd_["tot_t"] += (imp + self_q) * r["pt"]
        cons["exp"]["kwh"] += exp
        cons["exp"]["o"] -= exp * fi_o / 100.0
        cons["exp"]["t"] -= exp * r["fi_t"] / 100.0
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

    if has_pv:
        for day_, kwh_ in balanced.items():
            sk = season_key(day_)
            for acc in [sol[day_.strftime("%Y-%m")], sol["_all"]] + ([sol[sk]] if sk else []):
                acc["cut"] += kwh_

    # Überschuss-Modell je Tag: Haus und Auto bekommen PV zuerst; nur was übrig bleibt (sonst exportiert), geht an Heizung + Warmwasser.
    for day_, d_ in sold.items():
        self_d = max(d_["pv"] - d_["exp"], 0.0)
        rest_d = max(d_["imp"] + self_d - d_["ev"] - d_["dhw"] - d_["heat"], 0.0)
        others = d_["ev"] + rest_d
        wp = d_["heat"] + d_["dhw"]                      # Wärmepumpe: Heizung und Warmwasser
        wp_pv = min(wp, max(self_d - others, 0.0))
        oth_pv = min(self_d - wp_pv, others) if others > 0 else 0.0
        frac = wp_pv / wp if wp > 0 else 0.0
        fit_avg = d_["pv_fit"] / d_["pv"] if d_["pv"] > 0 else 0.0
        for acc in [sol[d_["mon"]], sol["_all"]] + ([sol[d_["sk"]]] if d_["sk"] else []):
            for k in ("heat", "dhw"):
                acc["b_" + k + "_pv"] += d_[k] * frac
                acc["b_" + k + "_pv_fit"] += d_[k] * frac * fit_avg
            for sfx in ("o", "t"):
                for k in ("heat", "dhw"):
                    acc["b_" + k + "_" + sfx] += d_[k + "_" + sfx] * (1.0 - frac)   # nur der Netzanteil kostet
                acc["b_ev_" + sfx] += d_["ev_" + sfx]
                acc["b_rest_" + sfx] += d_["tot_" + sfx] - d_["ev_" + sfx] - d_["dhw_" + sfx] - d_["heat_" + sfx]
            if others > 0:
                acc["b_ev_pv"] += oth_pv * d_["ev"] / others
                acc["b_rest_pv"] += oth_pv * rest_d / others

    days_equiv = tot["q"] / 96.0
    fee_o = float(cfg["octopus"]["base_fee_eur_month"]) * 12 / 365.0
    fee_t = float(cfg["tibber"]["base_fee_eur_month"]) * 12 / 365.0
    fee_of = lambda s, dq: (fee_o if s.startswith("octopus") else fee_t) * dq / 96.0

    intraday = None
    if intra and len({r["loc"].date() for r, _ in intra}) == 1:
        acc_c = {s_: 0.0 for s_ in scen_ids}
        intraday = []
        for n, (r, c) in enumerate(intra, 1):
            for s_ in scen_ids:
                acc_c[s_] += c[s_] / 100.0
            intraday.append({"t": r["loc"].strftime("%H:%M"), "octopus_ct": r["po"], "tibber_ct": r["pt"], "import_kwh": r["imp"],
                             "cum": {s_: acc_c[s_] + fee_of(s_, n) for s_ in scen_ids}})

    labels = {"ev": ("Auto (Netzladung)", has_ev), "dhw": ("Warmwasser (WP + Heizstab)", has_dhw),
              "heat": ("Heizung (WP)", has_heat), "rest": ("Haushalt & Rest", True), "exp": ("Einspeisung (Gutschrift)", True)}
    consumers = []
    for k, (label, avail) in labels.items():
        if not avail:
            continue
        c_ = cons[k]
        consumers.append({
            "id": k, "label": label, "kwh": c_["kwh"], "octopus_eur": c_["o"], "tibber_eur": c_["t"],
            "diff_eur": c_["t"] - c_["o"],
            "octopus_ct": c_["o"] / c_["kwh"] * 100 if c_["kwh"] and k != "exp" else None,
            "tibber_ct": c_["t"] / c_["kwh"] * 100 if c_["kwh"] and k != "exp" else None,
        })

    def solar_month(a):
        """Solarumlage: Autarkiegrad x Verbrauch je Kategorie (Verbrauch gesamt = Netzbezug + PV - Einspeisung)."""
        self_kwh = max(a["pv"] - a["exp"], 0.0)
        total = a["imp"] + self_kwh
        aut = self_kwh / total if total > 0 else 0.0
        rest = max(total - a["ev"] - a["dhw"] - a["heat"], 0.0)
        deficit = max(a["ev"] + a["dhw"] + a["heat"] - total, 0.0)  # > 0: Messwerte passen nicht zusammen
        p_o = a["imp_o"] / a["imp"] if a["imp"] > 0 else 0.0
        p_t = a["imp_t"] / a["imp"] if a["imp"] > 0 else 0.0
        fit_t = a["pv_fit"] / a["pv"] if a["pv"] > 0 else 0.0
        cats = []
        for k, label, kwh, on in (("heat", "Heizung (WP)", a["heat"], has_heat), ("dhw", "Warmwasser", a["dhw"], has_dhw),
                                  ("ev", "Auto", a["ev"], has_ev), ("rest", "Haus (Rest)", rest, True),
                                  ("all", "Gesamt", total, True)):
            if not on:
                continue
            sol_k = kwh * aut
            grid_k = kwh - sol_k
            cats.append({"id": k, "label": label, "kwh": kwh, "solar_kwh": sol_k, "grid_kwh": grid_k,
                         "cost_octopus_eur": grid_k * p_o / 100.0, "cost_tibber_eur": grid_k * p_t / 100.0,
                         "solar_value_octopus_eur": sol_k * fi_o / 100.0, "solar_value_tibber_eur": sol_k * fit_t / 100.0})
        cats_b = []
        for k, label, kwh, pv_k, on in (("heat", "Heizung (WP)", a["heat"], a["b_heat_pv"], has_heat), ("dhw", "Warmwasser", a["dhw"], a["b_dhw_pv"], has_dhw),
                                        ("ev", "Auto", a["ev"], a["b_ev_pv"], has_ev), ("rest", "Haus (Rest)", rest, a["b_rest_pv"], True)):
            if not on:
                continue
            if k == "rest":
                pv_k = min(pv_k, kwh)
            # Heizung und Warmwasser: nur der Netzanteil kostet, der Überschuss-PV-Anteil ist gratis bzw. zur Einspeisevergütung bewertbar.
            # Alle anderen Kategorien: kompletter Verbrauch zum jeweiligen Preis (PV-Anteil wie eingekaufter Strom).
            cats_b.append({"id": k, "label": label, "kwh": kwh, "solar_kwh": pv_k, "grid_kwh": kwh - pv_k,
                           "cost_octopus_eur": max(a["b_" + k + "_o"], 0.0) / 100.0 if kwh > 0 else 0.0,
                           "cost_tibber_eur": max(a["b_" + k + "_t"], 0.0) / 100.0 if kwh > 0 else 0.0,
                           "solar_value_octopus_eur": pv_k * fi_o / 100.0 if k in ("heat", "dhw") else 0.0,
                           "solar_value_tibber_eur": a["b_" + k + "_pv_fit"] / 100.0 if k in ("heat", "dhw") else 0.0})
        cats_b.append({"id": "all", "label": "Gesamt", "kwh": total, "solar_kwh": sum(c["solar_kwh"] for c in cats_b),
                       "grid_kwh": sum(c["grid_kwh"] for c in cats_b),
                       **{f: sum(c[f] for c in cats_b) for f in ("cost_octopus_eur", "cost_tibber_eur", "solar_value_octopus_eur", "solar_value_tibber_eur")}})
        cred_o, cred_t = a["exp"] * fi_o / 100.0, a["exp_fit"] / 100.0
        fee_o_m, fee_t_m = fee_of("octopus", a["q"]), fee_of("tibber", a["q"])
        grid_o, grid_t = a["imp_o"] / 100.0, a["imp_t"] / 100.0
        return {"days": a["q"] / 96.0, "pv_kwh": a["pv"],
                "recon": {"grid_octopus_eur": grid_o, "grid_tibber_eur": grid_t,
                          "credit_octopus_eur": cred_o, "credit_tibber_eur": cred_t,
                          "fee_octopus_eur": fee_o_m, "fee_tibber_eur": fee_t_m,
                          "total_octopus_eur": grid_o - cred_o + fee_o_m, "total_tibber_eur": grid_t - cred_t + fee_t_m}, "export_kwh": a["exp"], "self_kwh": self_kwh,
                "import_kwh": a["imp"], "consumption_kwh": total, "autarky": aut,
                "self_share_of_pv": self_kwh / a["pv"] if a["pv"] > 0 else None,
                "price_octopus_ct": p_o, "price_tibber_ct": p_t, "feed_in_octopus_ct": fi_o, "feed_in_tibber_ct": fit_t,
                "cats": cats, "cats_surplus": cats_b, "deficit_kwh": deficit, "balanced_kwh": a["cut"]}

    solar = None
    if has_pv:
        solar = {"months": [dict(key=k, **solar_month(sol[k])) for k in sorted(x for x in sol if x[0].isdigit())],
                 "seasons": [dict(key=k[1:], label=f"{k[1:]}/{(int(k[1:]) + (1 if hs_a > hs_e else 0)) % 100:02d}" if hs_a > hs_e else k[1:],
                                  days_expected=sum(calendar.monthrange(int(k[1:]) + (1 if hs_a > hs_e and mm <= hs_e else 0), mm)[1]
                                                    for mm in range(1, 13) if (hs_a <= mm <= hs_e if hs_a <= hs_e else (mm >= hs_a or mm <= hs_e))),
                                  **solar_month(sol[k])) for k in sorted(x for x in sol if x.startswith("S"))],
                 "season_months": [hs_a, hs_e],
                 "total": solar_month(sol["_all"])}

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

    # Tagesansicht: Preise für den ganzen Kalendertag (Day-Ahead steht am Vortag fest), Verbrauch nur bis jetzt
    day_prices = None
    if intraday:
        day = recs[0]["loc"].date()
        t0 = int(datetime.combine(day, dtime.min, tz).timestamp())
        t1 = int(datetime.combine(day + timedelta(days=1), dtime.min, tz).timestamp())
        imp_by_ts = {r["ts"]: r["imp"] for r in recs}
        day_prices = [{"ts": ts, "t": tariffs.local(ts).strftime("%H:%M"), "octopus_ct": tariffs.octopus_ct(ts),
                       "tibber_ct": tariffs.tibber_ct(ts, spot.get(ts), api.get(ts)), "import_kwh": imp_by_ts.get(ts)}
                      for ts in range(t0, t1, Q)]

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
        "billing_day": int(cfg.get("billing_day", 12)),
        "has_heat": has_heat, "consumers": consumers, "has_pv": has_pv, "solar": solar, "intraday": intraday, "day_prices": day_prices,
        "has_bat": bat_on,
        "battery": ({"capacity_kwh": float(bcfg["capacity_kwh"]), "usable_share": float(bcfg.get("usable_share", 0.9)),
                     "max_kw": float(bcfg.get("max_kw", 5.0)), "round_trip_eff": float(bcfg.get("round_trip_eff", 1.0)),
                     "wear_ct_per_kwh": float(bcfg.get("wear_ct_per_kwh", 0.0))} if bat_on else None),
        "breakdown": {"ev_eur": sav["ev"], "dhw_eur": sav["dhw"], "bat_eur": sav["bat"], "bat_octopus_eur": sav["bat_o"]},
        "dhw_profile": {"shares": dhw_profile, "source": dhw_profile_src},
        "scenarios": scenarios, "deltas": deltas,
        "fee_per_day": {"octopus": fee_o, "tibber": fee_t},
        "kpi": {
            "import_kwh": tot["imp"], "export_kwh": exp_kwh, "ev_grid_kwh": ev_kwh, "ev_moved_kwh": moved_kwh,
            "dhw_grid_kwh": dhw_kwh, "dhw_moved_kwh": dhw_moved_kwh,
            "bat_discharge_kwh_tibber": mv_tb["bat"] if bat_on else 0.0,
            "bat_discharge_kwh_octopus": mv_ob["bat"] if bat_on else 0.0,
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
        warns.append(f"Tibber-Aufschlag aus der Konfiguration: {cfg['tibber']['offset_ct_gross']} ct/kWh brutto (keine API-Preise zum Kalibrieren). "
                     "Stichproben prüfen: python -m tarifvergleich.calib 2026-11-28 16:00=39.42 17:30=42.90")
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


def _daily_pv(db, tariffs, today, synth=None):
    """Tageserträge: lange Historie (CSV) hat Vorrang, die HA-Messwerte füllen fehlende Tage; heute gilt das Maximum."""
    day = {}
    with db.conn() as c:
        for r in c.execute("SELECT day, kwh FROM pv_daily"):
            day[date.fromisoformat(r["day"])] = r["kwh"]
        ha = defaultdict(float)
        for r in c.execute("SELECT ts, kwh FROM energy WHERE channel='pv_production'"):
            ha[tariffs.local(r["ts"]).date()] += r["kwh"]
    for d, kwh in ha.items():
        if d not in day:
            day[d] = kwh
        elif d == today:
            day[d] = max(day[d], kwh)
    # Monatswerte (CSV) füllen nur Monate ohne jeden Tageswert, gleichmäßig auf die Tage verteilt; der laufende Monat bleibt außen vor
    with db.conn() as c:
        monthly = [(r["month"], r["kwh"]) for r in c.execute("SELECT month, kwh FROM pv_monthly")]
    have = {(d.year, d.month) for d in day}
    for key, kwh in monthly:
        y, m = int(key[:4]), int(key[5:7])
        if (y, m) in have or (y, m) >= (today.year, today.month):
            continue
        dim = calendar.monthrange(y, m)[1]
        for i in range(1, dim + 1):
            day[date(y, m, i)] = kwh / dim
            if synth is not None:
                synth.add(date(y, m, i))
    return day


def _weather_days(db):
    with db.conn() as c:
        return {date.fromisoformat(r["day"]): (r["temp_mean"], r["sun_h"]) for r in c.execute("SELECT day, temp_mean, sun_h FROM weather_daily")}


def _hdd(t, limit=15.0, room=20.0):
    """Heizgradtage Gt 20/15: an Tagen mit Mitteltemperatur unter der Heizgrenze 20 °C - Tagesmittel, sonst 0."""
    return room - t if t is not None and t < limit else 0.0


def _weather_stats(wd, y, m, last):
    """Mitteltemperatur, Sonnenstunden und Heizgradtage für die Tage 1..last (None, wenn Wetter für die Tage fehlt)."""
    ds = [date(y, m, i) for i in range(1, last + 1)]
    if not all(d in wd and wd[d][0] is not None for d in ds):
        return None
    sun = [wd[d][1] for d in ds]
    return {"temp": statistics.fmean(wd[d][0] for d in ds), "sun": sum(s_ for s_ in sun if s_ is not None) if all(s_ is not None for s_ in sun) else None,
            "hdd": sum(_hdd(wd[d][0]) for d in ds)}


def _normal_months(day, today, n_months=13, wd=None, synth=frozenset()):
    """Ertrag je Monat im Vergleich zum Mittel derselben Tage in den anderen Jahren (laufender Monat: bis gestern)."""
    out = []
    y, m = today.year, today.month
    for _ in range(n_months):
        dim = calendar.monthrange(y, m)[1]
        last = today.day - 1 if (y, m) == (today.year, today.month) else dim
        if last >= 1:
            days = [date(y, m, i) for i in range(1, last + 1)]
            have = sum(1 for d in days if d in day)
            if have >= 0.9 * len(days):
                actual = sum(day.get(d, 0.0) for d in days)
                prev, approx = [], 0
                for y2 in sorted({d.year for d in day} - {y}):
                    if last > calendar.monthrange(y2, m)[1]:
                        continue
                    ds = [date(y2, m, i) for i in range(1, last + 1)]
                    if all(d in day for d in ds):
                        prev.append(sum(day[d] for d in ds))
                        if last < calendar.monthrange(y2, m)[1] and any(d in synth for d in ds):
                            approx += 1  # Teilmonat aus einem Monatswert anteilig geschätzt
                row = {"key": f"{y}-{m:02d}", "year": y, "month": m, "days": last, "complete": last == dim,
                       "actual_kwh": actual, "n_years": len(prev), "normal_kwh": None, "min_kwh": None, "max_kwh": None,
                       "pct": None, "diff_kwh": None, "approx_years": approx}
                if wd:
                    cur_w = _weather_stats(wd, y, m, last)
                    others = [w for w in (_weather_stats(wd, y2, m, last) for y2 in sorted({d.year for d in wd} - {y})
                                          if last <= calendar.monthrange(y2, m)[1]) if w]
                    if cur_w and others:
                        nt = statistics.fmean(w["temp"] for w in others)
                        suns = [w["sun"] for w in others if w["sun"] is not None]
                        nh = statistics.fmean(w["hdd"] for w in others)
                        row["weather"] = {"temp": cur_w["temp"], "temp_normal": nt, "temp_diff": cur_w["temp"] - nt,
                                          "sun_h": cur_w["sun"], "sun_normal_h": statistics.fmean(suns) if suns else None,
                                          "sun_pct": (cur_w["sun"] / statistics.fmean(suns) * 100) if suns and cur_w["sun"] is not None and statistics.fmean(suns) > 0 else None,
                                          "hdd": cur_w["hdd"], "hdd_normal": nh, "hdd_pct": cur_w["hdd"] / nh * 100 if nh > 0 else None,
                                          "n_years": len(others)}
                if prev:
                    nm = statistics.fmean(prev)
                    row.update({"normal_kwh": nm, "min_kwh": min(prev), "max_kwh": max(prev),
                                "pct": actual / nm * 100 if nm > 0 else None, "diff_kwh": actual - nm})
                out.append(row)
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return list(reversed(out))


def solar_years(cfg, db, tariffs):
    """Solarerzeugung (Kanal pv_production und PV-Historie) je Monat und Jahr, kumuliert, sowie Vergleich mit dem Normalertrag."""
    today = tariffs.local(int(time.time())).date()
    synth = set()
    day = _daily_pv(db, tariffs, today, synth)
    if not day:
        return {"has_pv": False}
    years = {}
    for d, kwh in sorted(day.items()):
        y = years.setdefault(d.year, {"months": [0.0] * 12, "days": [0] * 12, "cum": [None] * 366, "total": 0.0})
        y["months"][d.month - 1] += kwh
        y["days"][d.month - 1] += 1
        y["total"] += kwh
    for yr, y in years.items():
        acc, last = 0.0, max(d for d in day if d.year == yr)
        first = min(d for d in day if d.year == yr)
        for i in range(first.timetuple().tm_yday - 1, last.timetuple().tm_yday):  # Kurve beginnt am ersten Datentag
            dd = date.fromordinal(date(yr, 1, 1).toordinal() + i)
            acc += day.get(dd, 0.0)
            y["cum"][i] = acc
        y["last_day"] = last.isoformat()
        y["first_day"] = min(d for d in day if d.year == yr).isoformat()
        y["days_total"] = sum(y["days"])
        y["months_full"] = [y["days"][m] >= calendar.monthrange(yr, m + 1)[1] for m in range(12)]
    return {"has_pv": True, "years": {str(k): v for k, v in sorted(years.items())}, "first": min(day).isoformat(),
            "last": max(day).isoformat(), "normal": _normal_months(day, today, wd=_weather_days(db), synth=synth)}
