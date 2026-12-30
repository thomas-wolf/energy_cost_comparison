"""Tests für Kernlogik. Ausführen: python -m pytest -q   (oder: python tests/test_core.py)"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tarifvergleich import check, compare, config, meters, prices  # noqa: E402
from tarifvergleich.db import Db  # noqa: E402
from tarifvergleich.tariffs import Tariffs, build_octopus_quarters  # noqa: E402


def mkenv():
    cfg = config.load("/nonexistent")
    cfg["channels"] = {"grid_import": {}, "grid_export": {}, "ev": {}}
    db = Db(tempfile.mktemp(suffix=".db"))
    return cfg, db, Tariffs(cfg, db)


def test_octopus_zones_cover_day():
    arr = build_octopus_quarters(config.DEFAULTS["octopus"]["zones"])
    assert len(arr) == 96 and arr[0] == 28.1 and arr[8] == 21.1 and arr[4 * 19] == 33.1 and arr[95] == 28.1


def test_zone_gap_rejected():
    try:
        build_octopus_quarters([{"from": "00:00", "to": "12:00", "ct": 20}])
    except ValueError:
        return
    raise AssertionError("Lücke nicht erkannt")


def test_energy_charts_parse_and_expand():
    pts = prices.parse_energy_charts({"unix_seconds": [0, 3600], "price": [100.0, None]})
    assert pts == [(0, 100.0)]
    hourly = prices.expand_quarters([(0, 1.0), (3600, 2.0)])
    assert len(hourly) == 8 and hourly[3] == (2700, 1.0) and hourly[4] == (3600, 2.0)


def test_collect_intervals_and_gap(monkeypatch=None):
    cfg, db, _ = mkenv()
    cfg["channels"] = {"grid_import": {"source": "ha", "entity": "x"}}
    vals = iter([100.0, 101.0, 104.0, 3.0])
    orig = meters.read_channel
    meters.read_channel = lambda c, s, cache: next(vals)
    try:
        t0 = 1_800_000_000 - 1_800_000_000 % 900
        meters.collect(cfg, db, now=t0 + 20)           # erster Wert, kein Intervall
        meters.collect(cfg, db, now=t0 + 900 + 20)     # +1 kWh in 1 Viertelstunde
        meters.collect(cfg, db, now=t0 + 3 * 900 + 20) # +3 kWh über 2 Viertelstunden -> Lücke
        meters.collect(cfg, db, now=t0 + 4 * 900 + 20) # Zähler-Reset -> verworfen
    finally:
        meters.read_channel = orig
    with db.conn() as c:
        rows = [(r["ts"] - t0, round(r["kwh"], 3), r["res"]) for r in c.execute("SELECT * FROM energy ORDER BY ts")]
    assert rows == [(0, 1.0, "q"), (900, 1.5, "gap"), (1800, 1.5, "gap")], rows


def test_shift_moves_ev_to_cheapest_and_conserves_energy():
    cfg, db, t = mkenv()
    # eine Nacht: 22:00-06:00 lokal, Auto lädt teuer am Abend (18:00 ist außerhalb, 22:00 drin)
    base = 1_795_000_000
    base -= base % 900
    loc0 = t.local(base).replace(hour=22, minute=0, second=0, microsecond=0)
    start = int(loc0.timestamp())
    rows, spots = [], []
    for i in range(32):  # 8 Stunden
        ts = start + i * 900
        ev = 2.0 if i < 4 else 0.0          # lädt 22:00-23:00
        rows += [(ts, "grid_import", 0.1 + ev, "q"), (ts, "ev", ev, "q")]
        spots.append((ts, 200.0 if i < 8 else 20.0))  # später billiger
    with db.conn() as c:
        c.executemany("INSERT INTO energy(ts, channel, kwh, res) VALUES(?,?,?,?)", rows)
        c.executemany("INSERT INTO spot(ts, eur_mwh) VALUES(?,?)", spots)
    r = compare.compute(cfg, db, t)
    assert r["has_ev"] and abs(r["kpi"]["ev_moved_kwh"] - 8.0) < 1e-6
    assert r["scenarios"]["tibber_ev"]["energy_eur"] < r["scenarios"]["tibber"]["energy_eur"]
    # Energieerhaltung: gleiche kWh, nur andere Zeit
    assert abs(r["kpi"]["import_kwh"] - (0.1 * 32 + 8.0)) < 1e-6


def test_dhw_block_moves_to_cheapest_hour():
    cfg, db, t = mkenv()
    cfg["channels"]["dhw"] = {}
    base = 1_795_000_000
    start = int(t.local(base).replace(hour=10, minute=0, second=0, microsecond=0).timestamp())
    rows, spots = [], []
    for i in range(24):  # 10:00-16:00
        ts = start + i * 900
        dhw = 1.0 if 8 <= i < 12 else 0.0     # läuft 12:00-13:00 (teuer)
        rows += [(ts, "grid_import", 0.1 + dhw, "q"), (ts, "dhw", dhw, "q")]
        spots.append((ts, 50.0 if 16 <= i < 20 else 150.0))  # 14:00-15:00 am günstigsten
    with db.conn() as c:
        c.executemany("INSERT INTO energy(ts, channel, kwh, res) VALUES(?,?,?,?)", rows)
        c.executemany("INSERT INTO spot(ts, eur_mwh) VALUES(?,?)", spots)
    r = compare.compute(cfg, db, t)
    assert r["has_dhw"] and abs(r["kpi"]["dhw_moved_kwh"] - 4.0) < 1e-6
    assert r["breakdown"]["dhw_eur"] > 0
    assert abs(r["kpi"]["import_kwh"] - (0.1 * 24 + 4.0)) < 1e-6


def test_dhw_progressive_profile_changes_block_choice():
    cfg, db, t = mkenv()
    cfg["channels"]["dhw"] = {}
    cfg["dhw"]["profile"] = [1, 1, 1, 5]          # Verbrauch hängt am Ende des Blocks
    base = 1_795_000_000
    start = int(t.local(base).replace(hour=10, minute=0, second=0, microsecond=0).timestamp())
    rows, spots = [], []
    # Preise: Viertelstunde 14 (=13:30) sehr billig; Block mit Gewicht am Ende soll so liegen, dass sie ans Ende fällt
    for i in range(24):
        ts = start + i * 900
        dhw = 1.0 if 8 <= i < 12 else 0.0
        rows += [(ts, "grid_import", 0.1 + dhw, "q"), (ts, "dhw", dhw, "q")]
        spots.append((ts, 10.0 if i == 17 else 100.0))
    with db.conn() as c:
        c.executemany("INSERT INTO energy(ts, channel, kwh, res) VALUES(?,?,?,?)", rows)
        c.executemany("INSERT INTO spot(ts, eur_mwh) VALUES(?,?)", spots)
    r = compare.compute(cfg, db, t)
    assert r["dhw_profile"]["source"] == "konfiguriert" and abs(sum(r["dhw_profile"]["shares"]) - 1) < 1e-9
    assert r["breakdown"]["dhw_eur"] > 0
    assert abs(r["kpi"]["import_kwh"] - (0.1 * 24 + 4.0)) < 1e-6


def test_power_integration_and_boundary_interpolation():
    cfg, db, _ = mkenv()
    cfg["channels"] = {
        "grid_import": {"source": "ha", "entity": "p", "kind": "power", "direction": "positive"},
        "grid_export": {"source": "ha", "entity": "p", "kind": "power", "direction": "negative"},
    }
    meters._power.clear()
    series = {"v": 0.0}
    orig = meters._read_power_kw
    meters._read_power_kw = lambda c, s, cache: series["v"]
    try:
        t0 = 1_800_000_000 - 1_800_000_000 % 900
        # Quartal 1: 2 kW Bezug; Quartal 2: -1 kW (Einspeisung); Abtastung alle 30 s
        for step in range(0, 2 * 30 + 1):
            t = t0 + step * 30
            series["v"] = 2.0 if t < t0 + 900 else -1.0
            meters.sample_power(cfg, db, now=t)
            if step % 30 == 0 and step > 0:
                meters.collect(cfg, db, now=t + 1)
        # erste Collect-Zeile bei t0+900 hat keine Vorgänger -> nur Reading; zweite schreibt Quartal 2
    finally:
        meters._read_power_kw = orig
    with db.conn() as c:
        rows = {(r["channel"], r["ts"] - t0): r["kwh"] for r in c.execute("SELECT * FROM energy")}
    assert abs(rows[("grid_export", 900)] - 0.25) < 0.02, rows      # 1 kW * 0,25 h
    assert abs(rows.get(("grid_import", 900), 0.0)) < 0.02, rows


def test_session_counter_reset_counts_new_session():
    cfg, db, _ = mkenv()
    cfg["channels"] = {"ev": {"source": "ha", "entity": "s", "kind": "session"}}
    vals = iter([5.0, 7.0, 1.5])
    orig = meters.read_channel
    meters.read_channel = lambda c, s, cache: next(vals)
    try:
        t0 = 1_800_000_000 - 1_800_000_000 % 900
        for i in range(3):
            meters.collect(cfg, db, now=t0 + i * 900 + 20)
    finally:
        meters.read_channel = orig
    with db.conn() as c:
        got = [round(r["kwh"], 3) for r in c.execute("SELECT kwh FROM energy ORDER BY ts")]
    assert got == [2.0, 1.5], got


def test_gated_counter_counts_only_while_gate_on():
    cfg, db, _ = mkenv()
    cfg["channels"] = {"dhw_heater": {"source": "ha", "entity": "h", "kind": "gated",
                                      "gate": {"entity": "g", "equals": "Hot Water"}}}
    meters._power.clear()
    state = {"cnt": 100.0, "gate": False}
    o1, o2 = meters.read_channel, meters._gate_on
    meters.read_channel = lambda c, s, cache: state["cnt"]
    meters._gate_on = lambda c, g: state["gate"]
    try:
        t0 = 1_800_000_000 - 1_800_000_000 % 900
        for step in range(0, 61):               # 30 min, Abtastung alle 30 s
            state["cnt"] += 0.01                # Heizstab läuft durchgehend
            state["gate"] = 10 <= step < 40     # Warmwasser nur von Schritt 10 bis 40
            meters.sample_power(cfg, db, now=t0 + step * 30)
            if step in (30, 60):
                meters.collect(cfg, db, now=t0 + step * 30 + 1)
    finally:
        meters.read_channel, meters._gate_on = o1, o2
    with db.conn() as c:
        rows = [(r["ts"] - t0, r["kwh"]) for r in c.execute("SELECT * FROM energy")]
    assert len(rows) == 1 and abs(rows[0][1] - 0.01 * 10) < 0.012, rows   # Gate bis Schritt 40: ~10 Schritte in Viertelstunde 2


def test_gate_not_equals():
    o = meters.http_json
    try:
        for state, want in (("Hot Water", False), ("Heating", True), ("unavailable", False)):
            meters.http_json = lambda *a, **k: {"state": state}
            assert meters._gate_on({"home_assistant": {"url": "http://x", "token": "t"}}, {"entity": "g", "not_equals": "Hot Water"}) is want
    finally:
        meters.http_json = o


def test_parse_window_formats():
    assert compare.parse_window(["20:00", "07:00"]) == (1200, 420)
    assert compare.parse_window("20:00-07:00") == (1200, 420)
    assert compare.parse_window(["00:00", "00:00"]) == (0, 0)
    assert compare.parse_window("ganztags") == (0, 0)
    assert compare.parse_window([1200, "07:00"]) == (1200, 420)   # YAML-Sexagesimal
    assert compare.parse_window(["00", "24"]) == (0, 1440)        # nur Stunden
    assert compare.parse_window([0, 24]) == (0, 1440)
    assert compare.parse_window(["7:30", "20"]) == (450, 1200)
    for bad in (["00:00-24:00x"], "0", ["20:00"]):
        try:
            compare.parse_window(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_battery_arbitrage_respects_capacity_and_efficiency():
    from tarifvergleich import battery
    # 6 Stunden: 2 billig, 2 teuer, Netzbezug 3 kWh/h
    hours = [(20, 20, 3.0)] * 2 + [(40, 40, 3.0)] * 2 + [(20, 20, 3.0)] * 2
    delta, val = battery.plan_day(hours, usable_kwh=4.0, max_kw=5.0, round_trip_eff=0.9, wear_ct_per_kwh=0.0)
    charged = sum(d for d in delta if d > 0)
    out = -sum(d for d in delta if d < 0)
    assert abs(out - charged * 0.9) < 1e-3 and out <= 4.0 * 0.9 ** 0.5 + 1e-3
    assert all(d <= 0 for d in delta[2:4]) and val > 0
    # Spanne zu klein (Verluste + Verschleiß) -> nichts tun
    delta, val = battery.plan_day([(20, 20, 3.0), (22, 22, 3.0)], 4.0, 5.0, 0.9, 3.0)
    assert val == 0 and not any(delta)


def test_consumer_split_sums_to_total():
    cfg, db, t = mkenv()
    cfg["channels"]["heating"] = {}
    base = int(time.mktime((2025, 12, 1, 0, 0, 0, 0, 0, 0)))
    with db.conn() as c:
        for i in range(96):
            ts = base + i * 900
            for ch, v in (("grid_import", 0.5), ("ev", 0.2), ("heating", 0.1)):
                c.execute("INSERT INTO energy(ts,channel,kwh,res) VALUES (?,?,?,'q')", (ts, ch, v))
            c.execute("INSERT INTO spot(ts, eur_mwh) VALUES (?,?)", (ts, 80.0))
    d = compare.compute(cfg, db, t)
    cs = {c["id"]: c for c in d["consumers"]}
    assert {"ev", "heat", "rest"} <= set(cs) and abs(cs["heat"]["kwh"] - 9.6) < 1e-6
    assert abs(sum(c["octopus_eur"] for c in d["consumers"]) - d["scenarios"]["octopus"]["energy_eur"]) < 1e-6


def test_solar_umlage_autarky_times_consumption():
    cfg, db, t = mkenv()
    base = int(time.mktime((2025, 12, 1, 0, 0, 0, 0, 0, 0)))
    with db.conn() as c:
        for i in range(96):
            ts = base + i * 900
            for ch, v in (("grid_import", 0.3), ("grid_export", 0.1), ("pv_production", 0.2), ("ev", 0.1)):
                c.execute("INSERT INTO energy(ts,channel,kwh,res) VALUES (?,?,?,'q')", (ts, ch, v))
            c.execute("INSERT INTO spot(ts, eur_mwh) VALUES (?,?)", (ts, 80.0))
    d = compare.compute(cfg, db, t)
    tot = d["solar"]["total"]
    # Eigenverbrauch 0,1/Viertelstunde, Netzbezug 0,3 -> Verbrauch 0,4, Autarkie 25 %
    assert abs(tot["autarky"] - 0.25) < 1e-9 and abs(tot["consumption_kwh"] - 38.4) < 1e-6
    cats = {c["id"]: c for c in tot["cats"]}
    assert abs(cats["ev"]["solar_kwh"] - 9.6 * 0.25) < 1e-6 and abs(cats["ev"]["kwh"] - 9.6) < 1e-6
    assert abs(sum(cats[k]["kwh"] for k in ("ev", "rest")) - cats["all"]["kwh"]) < 1e-6
    # Überleitung: Netzkosten - Einspeisung + Grundgebühr = Gesamtkosten des Tarifvergleichs
    rc = tot["recon"]
    assert abs(rc["total_octopus_eur"] - d["scenarios"]["octopus"]["total_eur"]) < 1e-9
    assert abs(rc["total_tibber_eur"] - d["scenarios"]["tibber"]["total_eur"]) < 1e-9
    assert abs(cats["all"]["cost_octopus_eur"] - rc["grid_octopus_eur"]) < 1e-9
    # Heizsaison Sep-Mai: Dezember 2025 gehört zu S2025 (2025/26) und entspricht hier dem Gesamtzeitraum
    ss = d["solar"]["seasons"]
    assert [y["key"] for y in ss] == ["2025"] and ss[0]["label"] == "2025/26" and ss[0]["days_expected"] == 273
    assert abs(ss[0]["consumption_kwh"] - tot["consumption_kwh"]) < 1e-9
    assert [m["key"] for m in d["solar"]["months"]] == ["2025-12"]


def test_surplus_model_gives_heatpump_only_leftover_pv():
    cfg, db, t = mkenv()
    day1 = int(time.mktime((2025, 12, 1, 0, 0, 0, 0, 0, 0)))
    day2 = day1 + 86400
    with db.conn() as c:
        for i in range(96):
            for base, imp, pv, exp, heat in ((day1, 0.0, 0.5, 0.1, 0.1), (day2, 0.4, 0.0, 0.0, 0.2)):
                ts = base + i * 900
                for ch, v in (("grid_import", imp), ("grid_export", exp), ("pv_production", pv), ("heating", heat), ("dhw", heat / 2)):
                    c.execute("INSERT INTO energy(ts,channel,kwh,res) VALUES (?,?,?,'q')", (ts, ch, v))
                c.execute("INSERT OR IGNORE INTO spot(ts, eur_mwh) VALUES (?,?)", (ts, 80.0))
    d = compare.compute(cfg, db, t)
    tot = d["solar"]["total"]
    a = {c["id"]: c for c in tot["cats"]}
    b = {c["id"]: c for c in tot["cats_surplus"]}
    # Tag 1: PV-Eigenverbrauch 38,4; Haus 24,0 zuerst, Überschuss 14,4 = genau Heizung 9,6 + Warmwasser 4,8
    # Tag 2: kein PV -> Heizung 19,2 und Warmwasser 9,6 kWh komplett aus dem Netz
    fit = cfg["octopus"]["feed_in_ct_kwh"] / 100.0
    assert abs(b["heat"]["kwh"] - 28.8) < 1e-6 and abs(b["heat"]["solar_kwh"] - 9.6) < 1e-6
    assert abs(b["dhw"]["kwh"] - 14.4) < 1e-6 and abs(b["dhw"]["solar_kwh"] - 4.8) < 1e-6
    assert abs(a["heat"]["solar_kwh"] - 14.4) < 1e-6          # Umlagemodell: Autarkie 50 % x 28,8
    exp_cost = sum(0.2 * t.octopus_ct(day2 + i * 900) for i in range(96)) / 100.0
    assert abs(b["heat"]["cost_octopus_eur"] - exp_cost) < 1e-6   # nur der Netzanteil (Tag 2) kostet
    assert abs(b["dhw"]["cost_octopus_eur"] - exp_cost / 2) < 1e-6
    assert abs(b["heat"]["solar_value_octopus_eur"] - 9.6 * fit) < 1e-6
    assert abs(b["dhw"]["solar_value_octopus_eur"] - 4.8 * fit) < 1e-6
    assert abs(b["all"]["kwh"] - a["all"]["kwh"]) < 1e-6
    assert abs(b["rest"]["solar_kwh"] - 24.0) < 1e-6          # Haus nutzt die PV zuerst, Preis wie eingekauft
    assert abs(b["all"]["solar_kwh"] - 38.4) < 1e-6


def test_day_balance_and_jumps_keep_categories_consistent():
    cfg, db, t = mkenv()
    day1 = int(time.mktime((2025, 12, 1, 0, 0, 0, 0, 0, 0)))
    with db.conn() as c:
        for i in range(96):
            for base, ev in ((day1, 0.1), (day1 + 86400, 0.9)):   # Tag 2: Auto allein > Netzbezug
                ts = base + i * 900
                for ch, v in (("grid_import", 0.4), ("grid_export", 0.0), ("pv_production", 0.0), ("ev", ev)):
                    c.execute("INSERT INTO energy(ts,channel,kwh,res) VALUES (?,?,?,'q')", (ts, ch, v))
                c.execute("INSERT OR IGNORE INTO spot(ts, eur_mwh) VALUES (?,?)", (ts, 80.0))
        c.execute("UPDATE energy SET kwh=1613.8 WHERE channel='ev' AND ts=?", (day1,))   # Zählersprung an Tag 1
    tot = compare.compute(cfg, db, t)["solar"]["total"]
    for key in ("cats", "cats_surplus"):
        x = {c_["id"]: c_ for c_ in tot[key]}
        assert abs(x["ev"]["kwh"] - (9.5 + 38.4)) < 1e-6      # Sprung ignoriert, Tag 2 auf Gesamtverbrauch gekürzt
        assert abs(x["rest"]["kwh"] - 28.9) < 1e-6
        assert abs(sum(x[n]["kwh"] for n in x if n != "all") - x["all"]["kwh"]) < 1e-6
        assert abs(sum(x[n]["grid_kwh"] for n in x if n != "all") - 76.8) < 1e-6
    assert tot["deficit_kwh"] < 1e-6 and abs(tot["balanced_kwh"] - 48.0) < 1e-6
    assert "passt nicht" in check.report(db, t.tz)            # Prüfskript zeigt weiterhin Rohwerte


def test_counter_dropping_to_zero_does_not_count_total_again():
    cfg, db, t = mkenv()
    cfg["channels"] = {"ev": {"source": "ha", "entity": "sensor.x"}}
    vals = iter([5000.0, 0.0, 5001.0])
    old = meters.read_channel
    meters.read_channel = lambda *a: next(vals)
    try:
        base = 1_700_000_100 - 1_700_000_100 % 900
        for i in range(3):
            try:
                meters.collect(cfg, db, base + i * 900)
            except RuntimeError:
                pass  # einziger Kanal liefert 0: als Fehler gemeldet
    finally:
        meters.read_channel = old
    with db.conn() as c:
        assert abs(c.execute("SELECT SUM(kwh) FROM energy WHERE channel='ev'").fetchone()[0] - 1.0) < 1e-9


def test_counter_jumps_are_removed_and_not_collected():
    cfg, db, t = mkenv()
    cfg["channels"] = {"ev": {"source": "ha", "entity": "sensor.x"}}
    with db.conn() as c:
        c.execute("INSERT INTO energy(ts,channel,kwh,res) VALUES (900,'ev',1613.8,'h')")
        c.execute("INSERT INTO energy(ts,channel,kwh,res) VALUES (1800,'ev',2.75,'h')")
    assert meters.drop_implausible(cfg, db) == 1
    vals = iter([10.0, 6000.0, 6001.0])
    old = meters.read_channel
    meters.read_channel = lambda *a: next(vals)
    try:
        for i in range(3):
            meters.collect(cfg, db, 1_700_000_100 - 1_700_000_100 % 900 + i * 900)
    finally:
        meters.read_channel = old
    with db.conn() as c:
        assert abs(c.execute("SELECT SUM(kwh) FROM energy WHERE channel='ev'").fetchone()[0] - 3.75) < 1e-9


def test_heater_history_is_split_between_heating_and_hot_water():
    import json as js
    import websockets.sync.client as wsc
    cfg, db, t = mkenv()
    cfg["start_date"] = "2025-12-01"
    cfg["home_assistant"] = {"url": "http://ha", "token": "x"}
    gate = {"entity": "sensor.act", "equals": "Hot Water"}
    cfg["channels"] = {"heating": {"entity": "s.heat", "kind": "daily"}, "dhw": {"entity": "s.ww", "kind": "daily"},
                       "heat_heater": {"entity": "s.rod", "kind": "gated", "gate": gate},
                       "dhw_heater": {"entity": "s.rod", "kind": "gated", "gate": gate}}
    h0 = int(time.mktime((2025, 12, 1, 0, 0, 0, 0, 0, 0)))
    hist = {"s.heat": [2, 0, 3, 1], "s.ww": [0, 1, 1, 1], "s.rod": [4, 2, 4, 4]}
    with db.conn() as c:   # Stunde 3: Warmwasser-Heizstab gemessen = 0 -> alles Heizung
        c.executemany("INSERT INTO energy VALUES(?,'dhw_heater',0,'q')", [(h0 + 3 * 3600 + i * 900,) for i in range(4)])

    class Ws:
        def __init__(self): self.q = [{"type": "auth_required"}]
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def recv(self, timeout=None): return js.dumps(self.q.pop(0))
        def send(self, m):
            m = js.loads(m)
            if m["type"] == "auth":
                self.q.append({"type": "auth_ok"})
            elif m["type"].endswith("metadata"):
                self.q.append({"id": m["id"], "result": [{"statistic_id": s, "statistics_unit_of_measurement": "kWh"} for s in hist]})
            else:
                self.q.append({"id": m["id"], "result": {s: [{"start": (h0 + i * 3600) * 1000, "change": v} for i, v in enumerate(hist[s])] for s in m["statistic_ids"]}})
    old, wsc.connect = wsc.connect, lambda *a, **k: Ws()
    try:
        msg = meters.backfill_ha(cfg, db)
        assert "geschätzt aufgeteilt" in msg
        assert meters.backfill_ha(cfg, db).startswith("0 ")   # zweiter Lauf ändert nichts
    finally:
        wsc.connect = old
    with db.conn() as c:
        get = lambda ch: [round(c.execute("SELECT SUM(kwh) FROM energy WHERE channel=? AND ts>=? AND ts<?", (ch, h0 + i * 3600, h0 + (i + 1) * 3600)).fetchone()[0], 6) for i in range(4)]
        assert get("heat_heater") == [4, 0, 3, 4] and get("dhw_heater") == [0, 2, 1, 0]


def test_spot_falls_back_to_smard():
    from datetime import datetime, timedelta
    cfg, db, t = mkenv()
    today = datetime.now(t.tz).replace(hour=0, minute=0, second=0, microsecond=0)
    cfg["start_date"] = (today - timedelta(days=9)).date().isoformat()
    ts = lambda d: int((today + timedelta(days=d)).timestamp())
    weeks = [ts(-17) * 1000, ts(-10) * 1000, ts(-3) * 1000]
    calls, mode = [], {"ec": "down", "smard": "ok"}

    def fake(url, **k):
        calls.append(url)
        if "energy-charts" in url:
            if mode["ec"] == "down":
                raise RuntimeError("HTTP 503")
            last = ts(1) if mode["ec"] == "ok" else ts(-1)
            u = list(range(ts(-9), last, 900))
            return {"unix_seconds": u, "price": [50.0] * len(u)}
        if mode["smard"] == "down":
            raise RuntimeError("HTTP 500")
        if "index_" in url:
            return {"timestamps": weeks}
        w = int(url.rsplit("_", 1)[1].split(".")[0])
        return {"series": [[w + i * 900000, 80.0 if w // 1000 + i * 900 < ts(1) else None] for i in range(672)]}
    old, prices.http_json = prices.http_json, fake
    try:
        assert "SMARD" in prices.sync_spot(cfg, db)
        assert not any(str(weeks[0]) in u for u in calls)      # nur benötigte Wochen
        with db.conn() as c:
            r = c.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM spot").fetchone()
        assert r[0] == ts(-9) and r[1] == ts(1) - 900 and r[2] == (ts(1) - ts(-9)) // 900
        mode["ec"] = "stale"                                    # antwortet, aber ohne heutige Preise
        assert "SMARD" in prices.sync_spot(cfg, db)
        mode["ec"] = "ok"
        assert "SMARD" not in prices.sync_spot(cfg, db)
        mode.update(ec="down", smard="down")
        try:
            prices.sync_spot(cfg, db)
        except RuntimeError as e:
            assert "503" in str(e) and "500" in str(e)
        else:
            raise AssertionError("Ausfall beider Quellen nicht gemeldet")
    finally:
        prices.http_json = old


def test_solar_years_groups_by_year_and_month():
    cfg, db, t = mkenv()
    with db.conn() as c:
        for yr in (2024, 2025):
            for day in (1, 2):
                ts = int(time.mktime((yr, 6, day, 12, 0, 0, 0, 0, 0)))
                c.execute("INSERT INTO energy(ts,channel,kwh,res) VALUES (?,?,?,'h')", (ts, "pv_production", 10.0 * (yr - 2023)))
    d = compare.solar_years(cfg, db, t)
    assert list(d["years"]) == ["2024", "2025"]
    assert abs(d["years"]["2024"]["months"][5] - 20.0) < 1e-9 and abs(d["years"]["2025"]["total"] - 40.0) < 1e-9
    cum = d["years"]["2025"]["cum"]
    assert cum[0] is None and cum[-1] is None and abs(max(x for x in cum if x is not None) - 40.0) < 1e-9


def test_normal_months_percent_of_usual():
    from datetime import date
    day = {}
    for yr, per_day in ((2024, 2.0), (2025, 4.0), (2026, 1.5)):
        for dd in range(1, 31):
            day[date(yr, 11, dd)] = per_day
        for dd in range(1, 11):
            day[date(yr, 12, dd)] = per_day
    rows = compare._normal_months(day, date(2026, 12, 11), 2)
    nov, dec = rows
    assert nov["key"] == "2026-11" and nov["complete"] and nov["n_years"] == 2
    assert abs(nov["normal_kwh"] - 90.0) < 1e-9 and abs(nov["pct"] - 50.0) < 1e-9 and abs(nov["diff_kwh"] + 45.0) < 1e-9
    assert dec["days"] == 10 and not dec["complete"] and abs(dec["normal_kwh"] - 30.0) < 1e-9  # laufender Monat: bis gestern


def test_weather_in_normal_months():
    from datetime import date
    from tarifvergleich import weather
    rows = weather.parse_daily({"daily_units": {"sunshine_duration": "s"}, "daily": {
        "time": ["2025-11-01"], "temperature_2m_mean": [4.5], "sunshine_duration": [7200.0]}})
    assert rows == [("2025-11-01", 4.5, 2.0)]
    day, wd = {}, {}
    for yr, kwh, t, sun in ((2025, 4.0, 6.0, 3.0), (2026, 2.0, 2.0, 1.0)):
        for dd in range(1, 31):
            day[date(yr, 11, dd)] = kwh
            wd[date(yr, 11, dd)] = (t, sun)
    nov = compare._normal_months(day, date(2026, 12, 5), 2, wd=wd)[0]
    w = nov["weather"]
    assert abs(w["temp_diff"] + 4.0) < 1e-9 and abs(w["sun_pct"] - 100 / 3) < 1e-6
    assert abs(w["hdd_pct"] - 18 * 30 / (14 * 30) * 100) < 1e-6  # 20-2 gegen 20-6 je Tag


def test_monthly_csv_and_partial_month():
    from datetime import date
    from tarifvergleich import pvhistory
    text = '"Messzeit","Energie (MWh)"\n"Juni 2021","0.10"\n"Juli 2021","0.16"\n"Dez. 2021","0.27"\n"März 2022","1.2"\n"Dez. 2022","0.18"\n'
    rows = pvhistory.parse_monthly_csv(text)
    assert rows[0] == ("2021-07", 160.0)  # erster Ertragsmonat (Inbetriebnahme, Juni) fällt weg
    assert dict(rows)["2022-12"] == 180.0 and "2021-06" not in dict(rows)
    assert pvhistory.parse_monthly_csv('"Messzeit","Erzeugung (MWh)"\n"1. Jan. 2021 00:00","3.3"\n') == []
    day, synth = {}, set()
    for yr, kwh in ((2021, 270.0), (2022, 180.0)):  # Monatswerte -> gleichmäßig auf 31 Tage
        for i in range(1, 32):
            day[date(yr, 12, i)] = kwh / 31
            synth.add(date(yr, 12, i))
    for i in range(1, 12):
        day[date(2026, 12, i)] = 5.0  # 55 kWh in 11 Tagen
    dec = compare._normal_months(day, date(2026, 12, 12), 1, synth=synth)[0]
    assert dec["days"] == 11 and dec["n_years"] == 2 and dec["approx_years"] == 2
    assert abs(dec["normal_kwh"] - (225.0 * 11 / 31)) < 1e-6


def test_actual_allocate_scales_to_bill():
    from tarifvergleich import actual_export as ax
    cats = [{"id": "heat", "cost_octopus_eur": 90.0}, {"id": "dhw", "cost_octopus_eur": 30.0}, {"id": "ev", "cost_octopus_eur": 40.0},
            {"id": "rest", "cost_octopus_eur": 40.0}, {"id": "all", "cost_octopus_eur": 200.0}]
    recon = {"fee_octopus_eur": 15.0, "credit_octopus_eur": 5.0}
    cents, factor = ax.allocate(cats, recon, 211.80)   # berechnet 210 (200 + 15 - 5) -> Faktor 211,8/210
    assert sum(cents.values()) == 21180 and set(cents) == set(ax.KEYS)
    assert abs(cents["heat"] - 9000 * 211.8 / 210) <= 1 and abs(factor - 211.8 / 210) < 1e-9
    assert cents["rest"] == 21180 - cents["heat"] - cents["dhw"] - cents["ev"]  # Rest geht ins Haus
    try:
        ax.allocate(cats, recon, 0)
        assert False
    except ax.ExportError:
        pass


def test_day_prices_cover_whole_day():
    """Tagesansicht: Preise bis Mitternacht, auch wenn der Verbrauch erst bis mittags vorliegt."""
    import tempfile
    from datetime import date, datetime
    from zoneinfo import ZoneInfo
    from tarifvergleich import compare, config
    from tarifvergleich.db import Db
    from tarifvergleich.tariffs import Tariffs
    cfg = config.load("/nonexistent")
    cfg["channels"] = {"grid_import": {}}
    tz = ZoneInfo(cfg["timezone"])
    for day, n in ((date(2026, 12, 30), 96), (date(2026, 10, 25), 100), (date(2026, 3, 29), 92)):  # auch Zeitumstellung
        db = Db(tempfile.mkdtemp() + "/t.db")
        t0 = int(datetime(day.year, day.month, day.day, tzinfo=tz).timestamp())
        with db.conn() as c:
            c.executemany("INSERT INTO spot(ts, eur_mwh) VALUES(?,?)", [(t0 + i * 900, 100.0) for i in range(n - 1)])
            c.executemany("INSERT INTO energy(ts, channel, kwh, res) VALUES(?,?,?,?)", [(t0 + i * 900, "grid_import", 0.5, "q") for i in range(48)])
        d = compare.compute(cfg, db, Tariffs(cfg, db), day, day)
        p = d["day_prices"]
        assert len(d["intraday"]) == 48 and len(p) == n and p[0]["t"] == "00:00" and p[-1]["t"] == "23:45"
        assert p[60]["tibber_ct"] is not None and p[60]["import_kwh"] is None and p[10]["import_kwh"] == 0.5
        assert p[-1]["tibber_ct"] is None and p[-1]["octopus_ct"] is not None  # fehlender Börsenpreis = Lücke


def test_pvhistory_parsers():
    from tarifvergleich import pvhistory
    csv = "Datum;Ertrag\n01.11.2025;2,5\n2025-11-02,3.25\nSumme;5\n"
    assert pvhistory.parse_csv(csv) == [("2025-11-01", 2.5), ("2025-11-02", 3.25)]
    assert pvhistory.parse_csv("2025-11-01;2500", "Wh") == [("2025-11-01", 2.5)]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
