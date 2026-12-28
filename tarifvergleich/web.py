"""Flask-App: JSON-API und statisches Dashboard."""
import os
from datetime import date

from werkzeug.exceptions import HTTPException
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
        if isinstance(e, HTTPException):  # z. B. 404 für fehlende Dateien nicht als Serverfehler melden
            return e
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

    @app.post("/api/actual/<mode>")
    def api_actual(mode):
        """Vorschau bzw. Buchung der Stromrechnung eines Abrechnungsmonats als Split in Actual Budget."""
        from . import actual_export
        if mode not in ("preview", "export"):
            return jsonify({"error": "unbekannter Modus"}), 404
        b = request.get_json(silent=True) or {}
        try:
            bill = float(str(b["bill_eur"]).replace(",", ".")) if b.get("bill_eur") not in (None, "") else None
            res = actual_export.run(cfg, db, tariffs, _d(b.get("from")), _d(b.get("to")), bill, confirm=(mode == "export" and b.get("confirm") is True))
        except actual_export.ExportError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify(res)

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
            "actual_enabled": __import__("tarifvergleich.actual_export", fromlist=["enabled"]).enabled(cfg),
        })

    return app
