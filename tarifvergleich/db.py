"""SQLite-Zugriff. Alle Zeitstempel sind Unix-Sekunden (UTC) des Viertelstunden-Beginns."""
import json
import sqlite3
import threading
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS spot(
    ts INTEGER PRIMARY KEY, eur_mwh REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tibber(
    ts INTEGER PRIMARY KEY, total_ct REAL NOT NULL, energy_ct REAL, tax_ct REAL, fetched INTEGER);
CREATE TABLE IF NOT EXISTS energy(
    ts INTEGER NOT NULL, channel TEXT NOT NULL, kwh REAL NOT NULL,
    res TEXT NOT NULL DEFAULT 'q',          -- q=gemessen, gap=Lücke gleichverteilt, h=aus Stundenstatistik
    PRIMARY KEY(ts, channel));
CREATE TABLE IF NOT EXISTS reading(
    channel TEXT PRIMARY KEY, ts INTEGER NOT NULL, value REAL NOT NULL);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS weather_daily(            -- Tageswetter (Open-Meteo): Mitteltemperatur, Sonnenscheindauer
    day TEXT PRIMARY KEY, temp_mean REAL, sun_h REAL);
CREATE TABLE IF NOT EXISTS pv_daily(                -- lange Erzeugungshistorie (SolarEdge-API oder CSV), Tageswerte
    day TEXT PRIMARY KEY, kwh REAL NOT NULL, source TEXT);
CREATE TABLE IF NOT EXISTS pv_monthly(              -- Erzeugungshistorie als Monatswerte (CSV-Export des Portals)
    month TEXT PRIMARY KEY, kwh REAL NOT NULL, source TEXT);
"""


class Db:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        with self.conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)

    @contextmanager
    def conn(self):
        with self._lock:
            c = sqlite3.connect(self.path, timeout=30)
            c.row_factory = sqlite3.Row
            try:
                yield c
                c.commit()
            except Exception:
                c.rollback()
                raise
            finally:
                c.close()

    def kv_get(self, key, default=None):
        with self.conn() as c:
            r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def kv_set(self, key, value):
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO kv(key, value) VALUES(?,?)", (key, json.dumps(value)))
