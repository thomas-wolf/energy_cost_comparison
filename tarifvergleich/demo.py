"""Erzeugt synthetische Demodaten (nur zum Ausprobieren des Dashboards / für Tests).

    python -m tarifvergleich.demo [/pfad/zur/demo.db] [Tage]
    TV_DB=/tmp/demo.db python -m tarifvergleich      # Dashboard auf Demodaten
"""
import math
import random
import sys
import time
from datetime import datetime, timedelta

from . import config, prices
from .db import Db
from .tariffs import Tariffs

Q = 900


def generate(db, cfg, days=70, seed=7):
    rnd = random.Random(seed)
    tariffs = Tariffs(cfg, db)
    tz = tariffs.tz
    today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=days)
    spot, tib, energy = [], [], []
    ts = int(start.timestamp())
    end = int((today + timedelta(days=1)).timestamp())  # bis einschl. gestern + heute
    day_factor, last_day = 1.0, None
    ev_nights = set()
    while ts < end:
        loc = datetime.fromtimestamp(ts, tz)
        if loc.date() != last_day:
            last_day = loc.date()
            day_factor = math.exp(rnd.gauss(0, 0.35))  # Windlage etc.
            if rnd.random() < 0.55:
                ev_nights.add(last_day)
        h = loc.hour + loc.minute / 60
        shape = (75 + 55 * math.exp(-((h - 8) / 1.8) ** 2) + 110 * math.exp(-((h - 18.5) / 2.2) ** 2)
                 - 35 * math.exp(-((h - 13.5) / 2.5) ** 2) - 25 * math.exp(-((h - 3) / 2.5) ** 2))
        price = shape * day_factor + rnd.gauss(0, 8)
        if rnd.random() < 0.004:
            price += rnd.uniform(150, 350)  # Spitze
        spot.append((ts, price))
        tib.append((ts, price / 10 * 1.19 + 19.5))

        # Verbrauch
        cold = 1.0 + 0.5 * math.cos((loc.timetuple().tm_yday - 15) / 365 * 2 * math.pi)  # kälter im Winter
        base = 0.06 + 0.05 * (h > 17 and h < 22)
        wp = (0.18 + rnd.random() * 0.1) * cold if (5 <= h < 22) else 0.07 * cold
        ev_here = 0.0
        night_day = loc.date() if h >= 20 else loc.date() - timedelta(days=1)
        if night_day in ev_nights and (h >= 22 or h < 3.5):
            ev_here = 2.7
        dhw_here = [0.5, 0.8, 1.2, 1.5][int((h - 12.25) * 4)] * (1.75 if loc.weekday() == 6 else 1.0) if 12.25 <= h < 13.25 else 0.0  # progressiv
        pv = max(0.0, 0.35 * math.sin((h - 8.5) / 7.5 * math.pi)) if 8.5 <= h <= 16 else 0.0
        pv *= rnd.random() * 0.8
        load = base + wp + ev_here + dhw_here
        imp, exp = max(load - pv, 0), max(pv - load, 0)
        res = "q" if ts > int(time.time()) - 40 * 86400 else "h"
        if ts <= int(time.time()):
            energy += [(ts, "grid_import", imp, res), (ts, "grid_export", exp, res), (ts, "ev", ev_here, res), (ts, "dhw", dhw_here, res),
                       (ts, "pv_production", pv, res), (ts, "heating", wp, res)]
        ts += Q
    with db.conn() as c:
        c.executemany("INSERT OR REPLACE INTO spot(ts, eur_mwh) VALUES(?,?)", spot)
        c.executemany("INSERT OR REPLACE INTO energy(ts, channel, kwh, res) VALUES(?,?,?,?)", energy)
        recent = [t for t in tib if t[0] >= int(today.timestamp())]  # echte API-Preise nur heute
        c.executemany("INSERT OR REPLACE INTO tibber(ts, total_ct, energy_ct, tax_ct, fetched) VALUES(?,?,?,?,?)",
                      [(t, p, None, None, int(time.time())) for t, p in recent])
    cal = prices.recalibrate(cfg, db)
    db.kv_set("job:spot", {"ok": True, "msg": "Demo", "at": int(time.time()), "seconds": 0})
    return cal


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/tv-demo.db"
    days = int(sys.argv[2]) if len(sys.argv) > 2 else 70
    cfg = config.load("/nonexistent")
    cfg["db_path"] = path
    cfg["channels"] = {"grid_import": {}, "grid_export": {}, "ev": {}, "dhw": {}, "pv_production": {}, "heating": {}}
    print("Kalibrierung:", generate(Db(path), cfg, days))
