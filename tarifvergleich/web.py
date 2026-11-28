"""Flask-App: JSON-API und statisches Dashboard."""
import os
from datetime import date

from flask import Flask, jsonify, request, send_from_directory

from . import compare

STATIC = os.path.join(os.path.dirname(__file__), "static")


def _d(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def create_app(cfg, db, tariffs, runner=None):
    app = Flask(__name__, static_folder=STATIC, static_url_path="/static")
    app.json.sort_keys = False

    @app.errorhandler(Exception)
    def on_error(e):
        app.logger.exception("Fehler in %s", request.path)
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500

    @app.get("/")
    def index():
        return send_from_directory(STATIC, "index.html")

    @app.get("/healthz")
    def health():
        return "ok"

    @app.get("/api/compare")
    def api_compare():
        res = compare.compute(cfg, db, tariffs, _d(request.args.get("from")), _d(request.args.get("to")))
        return jsonify(res)

    @app.get("/api/solar-years")
    def api_solar_years():
        return jsonify(compare.solar_years(cfg, db, tariffs))

    @app.get("/api/status")
    def api_status():
        return jsonify(compare.status(cfg, db, tariffs, tuple(runner.jobs) if runner else ()))

    @app.post("/api/jobs/<name>/run")
    def api_run(name):
        if runner and runner.trigger(name):
            return jsonify({"ok": True, "job": name})
        return jsonify({"ok": False, "error": "unbekannter Job"}), 404

    @app.get("/api/config")
    def api_config():  # ohne Geheimnisse
        return jsonify({
            "octopus_zones": cfg["octopus"]["zones"], "ev": cfg["ev"],
            "octopus_feed_in_ct": cfg["octopus"]["feed_in_ct_kwh"],
            "tibber_feed_in": cfg["tibber"]["feed_in"],
            "channels": list((cfg.get("channels") or {}).keys()),
        })

    return app
