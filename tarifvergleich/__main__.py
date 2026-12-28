"""Start: python -m tarifvergleich   (Collector-Jobs + Webserver)"""
import logging
import os

from waitress import serve

from . import compare, config, meters, prices
from .db import Db
from . import pvhistory, weather
from .jobs import Job, Runner
from .tariffs import Tariffs
from .web import create_app


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()
    os.makedirs(os.path.dirname(cfg["db_path"]) or ".", exist_ok=True)
    db = Db(cfg["db_path"])
    tariffs = Tariffs(cfg, db)
    try:  # Konfigurationsfehler laut melden, aber Collector und Dashboard trotzdem starten
        compare.parse_window(cfg["ev"]["shift_window"], "ev.shift_window")
        compare.parse_window(cfg["dhw"]["window"], "dhw.window")
    except ValueError as e:
        logging.getLogger("config").error("KONFIGURATIONSFEHLER: %s – Dashboard zeigt den Fehler, Daten werden weiter gesammelt", e)

    meters.drop_implausible(cfg, db)  # vor dem ersten Seitenaufruf, unabhängig von Home Assistant

    jobs = [
        # Leistungssensoren (z. B. evcc_grid_power) alle 30 s abtasten und zu kWh integrieren
        Job("power", lambda: meters.sample_power(cfg, db), 30, run_at_start=True, start_delay_s=2, quiet=True),
        # Zähler: jede Viertelstunde, 20 s nach der vollen Viertelstunde
        Job("meters", lambda: meters.collect(cfg, db), 900, align=True, offset_s=20, run_at_start=True),
        # Tibber: stündlich (Preise für morgen erscheinen am frühen Nachmittag)
        Job("tibber", lambda: prices.sync_tibber(cfg, db, tariffs), 3600, run_at_start=True),
        # Börsenpreise (historisch + morgen): alle 3 h
        Job("spot", lambda: prices.sync_spot(cfg, db, tariffs), 3 * 3600, run_at_start=True),
        # HA-Stundenstatistik für die Vergangenheit: einmal beim Start, dann täglich
        Job("weather", lambda: weather.sync(cfg, db), 6 * 3600, run_at_start=True, start_delay_s=50),
        Job("pvhistory", lambda: pvhistory.sync(cfg, db), 12 * 3600, run_at_start=True, start_delay_s=40),
        Job("backfill", lambda: meters.backfill_ha(cfg, db), 24 * 3600, run_at_start=True, start_delay_s=20),
    ]
    runner = Runner(db, jobs)
    runner.start()
    app = create_app(cfg, db, tariffs, runner)
    port = int(os.environ.get("PORT", cfg["web"]["port"]))
    logging.getLogger("web").info("Dashboard auf http://0.0.0.0:%d", port)
    serve(app, host="0.0.0.0", port=port, threads=4)


if __name__ == "__main__":
    main()
