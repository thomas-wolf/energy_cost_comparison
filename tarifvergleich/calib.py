"""Tibber-Aufschlag aus Stichproben bestimmen (wenn die API ohne Vertrag keine Preise mehr liefert).

Aufruf:  python -m tarifvergleich.calib 2026-11-28 16:00=39.42 17:30=42.90 23:45=31.82
         (Datum, dann Uhrzeit=Gesamtpreis in ct/kWh laut Tibber-Webseite/-App, lokale Zeit)
Rechnet je Stichprobe  Preis - (1+MwSt) * Börsenpreis  und gibt den Median als offset_ct_gross aus.
Im Docker: docker compose exec tarifvergleich python -m tarifvergleich.calib ...
"""
import statistics
import sys
from datetime import datetime

from . import config
from .db import Db
from .tariffs import Tariffs


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 1
    cfg = config.load()
    db = Db(cfg["db_path"])
    tz = Tariffs(cfg, db).tz
    vat = float(cfg["vat"])
    offs = []
    for a in argv[1:]:
        hhmm, ct = a.split("=")
        ts = int(datetime.fromisoformat(f"{argv[0]} {hhmm}").replace(tzinfo=tz).timestamp())
        with db.conn() as c:
            r = c.execute("SELECT eur_mwh FROM spot WHERE ts=?", (ts,)).fetchone()
        if not r:
            print(f"{hhmm}: kein Börsenpreis in der Datenbank")
            continue
        off = float(ct.replace(",", ".")) - (1 + vat) * r["eur_mwh"] / 10.0
        offs.append(off)
        print(f"{hhmm}: Börse {r['eur_mwh'] / 10:.2f} ct netto -> Aufschlag {off:.2f} ct")
    if offs:
        print(f"Median {statistics.median(offs):.2f} ct (Streuung {statistics.pstdev(offs):.2f})  ->  tibber.offset_ct_gross")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
