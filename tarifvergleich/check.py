"""Prüft, ob die Messwerte zusammenpassen: python -m tarifvergleich.check

Gesamtverbrauch = Netzbezug + PV - Einspeisung muss mindestens so groß sein wie Auto + Heizung + Warmwasser.
Gezählt werden nur Viertelstunden mit Netzbezug (wie in der Auswertung)."""
from collections import defaultdict
from datetime import datetime

from . import config
from .db import Db
from .tariffs import Tariffs

COLS = ["grid_import", "grid_export", "pv_production", "ev", "heating", "heat_heater", "dhw", "dhw_heater"]
HEAD = ["Bezug", "Einsp.", "PV", "Auto", "Heiz", "Stab-H", "WW", "Stab-WW"]


def report(db, tz):
    with db.conn() as c:
        rows = c.execute("SELECT ts, channel, kwh, res FROM energy WHERE channel IN (%s)" % ",".join("?" * len(COLS)), COLS).fetchall()
    data = defaultdict(dict)
    for r in rows:
        data[r["ts"]][r["channel"]] = (r["kwh"], r["res"])
    mon = defaultdict(lambda: {"n": 0, "kwh": defaultdict(float), "cnt": defaultdict(int), "gap": defaultdict(float)})
    day = defaultdict(lambda: defaultdict(float))
    spikes = []
    for ts, d in data.items():
        if "grid_import" not in d:
            continue
        t = datetime.fromtimestamp(ts, tz)
        m = mon[t.strftime("%Y-%m")]
        m["n"] += 1
        for ch, (v, res) in d.items():
            m["kwh"][ch] += v
            m["cnt"][ch] += 1
            if res == "gap":
                m["gap"][ch] += v
            day[t.date()][ch] += v
            if v > 6.0:  # mehr als 24 kW in einer Viertelstunde
                spikes.append((v, ch, t, res))

    def balance(k):
        total = k.get("grid_import", 0) + max(k.get("pv_production", 0) - k.get("grid_export", 0), 0)
        dev = sum(k.get(x, 0) for x in ("ev", "heating", "heat_heater", "dhw", "dhw_heater"))
        return total, total - dev

    out = ["kWh je Monat (in Klammern: Anteil der Viertelstunden mit Wert)",
           f"{'Monat':8}" + "".join(f"{h:>13}" for h in HEAD) + f"{'Gesamt':>9}{'Haus':>8}"]
    for key in sorted(mon):
        m = mon[key]
        total, rest = balance(m["kwh"])
        cells = "".join(f"{m['kwh'][c]:7.0f} ({100 * m['cnt'][c] / m['n']:3.0f}%)" if m["cnt"][c] else f"{'-':>13}" for c in COLS)
        out.append(f"{key:8}{cells}{total:9.0f}{rest:8.0f}{'  <-- passt nicht' if rest < 0 else ''}")
    gaps = [(k, c, v) for k, m in sorted(mon.items()) for c, v in m["gap"].items() if v > 50]
    if gaps:
        out += ["", "Aus Lücken nachverteilt (über 50 kWh):"] + [f"  {k} {c}: {v:.0f} kWh" for k, c, v in gaps]
    worst = sorted(((balance(k)[1], d, k) for d, k in day.items()), key=lambda x: x[0])[:5]
    out += ["", "Tage mit der größten Abweichung (Haus = Gesamt - Auto - WP):"]
    for rest, d, k in worst:
        out.append(f"  {d}: Haus {rest:.1f} | " + " ".join(f"{h} {k.get(c, 0):.1f}" for c, h in zip(COLS, HEAD)))
    if spikes:
        out += ["", "Unplausibel große Einzelwerte (> 6 kWh je Viertelstunde):"]
        out += [f"  {t:%d.%m.%Y %H:%M} {ch}: {v:.1f} kWh ({res})" for v, ch, t, res in sorted(spikes, reverse=True)[:10]]
    return "\n".join(out)


def main():
    cfg = config.load()
    db = Db(cfg["db_path"])
    print(report(db, Tariffs(cfg, db).tz))


if __name__ == "__main__":
    main()
