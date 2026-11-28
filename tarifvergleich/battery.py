"""Batterie-Arbitrage: aus dem Netz laden, wenn der Strom günstig ist, und zu teuren Zeiten das Haus speisen.

Je Tag wird die Fahrweise optimal (dynamische Programmierung, Stundenraster) bestimmt:
  * Laden aus dem Netz mit Wirkungsgrad eff (Ladeverluste), Entladen mit eff (Entladeverluste),
  * Speicherstand nie über der freien Kapazität, Start leer (konservativ),
  * Entladung kann nur Netzbezug ersetzen (kein Export, der würde nur Einspeisevergütung bringen),
  * Verschleißkosten je entladener kWh – ein Zyklus lohnt sich nur, wenn die Preisdifferenz sie deckt.
Ergebnis je Stunde: Änderung des Netzbezugs in kWh (+ Laden, − Entladen).
"""
from functools import lru_cache

NEG = -1e18


@lru_cache(maxsize=16384)
def _plan(hours, step, nsteps, limit, eff, wear):
    """hours: Tupel (preis_laden, preis_entladen, netzbezug) je Stunde. Liefert (Netzänderung je Stunde, Wert in ct)."""
    best = [NEG] * (nsteps + 1)
    best[0] = 0.0
    back = []
    for p_in, p_out, imp in hours:
        nb = [NEG] * (nsteps + 1)
        bk = [0] * (nsteps + 1)
        for s, v in enumerate(best):
            if v <= NEG / 2:
                continue
            lo, hi = -min(limit, s), min(limit, nsteps - s)
            for k in [0] + [x for x in range(lo, hi + 1) if x != 0]:  # k=0 zuerst: bei Gleichstand nichts tun
                if k >= 0:
                    gain = -k * step / eff * p_in
                else:
                    out = -k * step
                    gain = min(out * eff, imp) * p_out - out * wear
                t = v + gain
                if t > nb[s + k] + 1e-9:
                    nb[s + k] = t
                    bk[s + k] = k
        back.append(bk)
        best = nb
    s = max(range(nsteps + 1), key=lambda i: (best[i], -i))
    value = best[s]
    delta = [0.0] * len(hours)
    for h in range(len(hours) - 1, -1, -1):
        k = back[h][s]
        imp = hours[h][2]
        if k > 0:
            delta[h] = k * step / eff
        elif k < 0:
            delta[h] = -min(-k * step * eff, imp)
        s -= k
    return tuple(delta), value


def plan_day(hours, usable_kwh, max_kw, round_trip_eff, wear_ct_per_kwh, step=0.5):
    """hours: Liste (preis_laden_ct, preis_entladen_ct, netzbezug_kwh) je Stunde des Tages.
    Liefert (Liste Netzänderung kWh je Stunde, Gewinn in ct nach Verschleiß)."""
    nsteps = int(usable_kwh / step + 1e-9)
    if nsteps < 1 or not hours:
        return [0.0] * len(hours), 0.0
    eff = max(0.3, min(1.0, float(round_trip_eff))) ** 0.5
    limit = max(1, int(float(max_kw) * 1.0 / step + 1e-9))
    key = tuple((round(a, 2), round(b, 2), round(c, 3)) for a, b, c in hours)
    delta, value = _plan(key, step, nsteps, limit, round(eff, 4), round(float(wear_ct_per_kwh), 3))
    return list(delta), value
