"""Tarifmodelle: Octopus (feste Zeitzonen) und Tibber (dynamisch, mit Kalibrierung)."""
from datetime import datetime
from zoneinfo import ZoneInfo


def _mins(s):
    if isinstance(s, int):  # YAML 1.1 liest unquotiertes 20:00 als Sexagesimalzahl = Minuten (1200)
        return s
    h, m = str(s).split(":")
    return int(h) * 60 + int(m)


def build_octopus_quarters(zones):
    """-> Liste mit 96 Preisen (ct/kWh brutto) je Viertelstunde des Tages."""
    arr = [None] * 96
    for z in zones:
        a, b, ct = _mins(z["from"]), _mins(z["to"]), float(z["ct"])
        if b <= a:  # über Mitternacht (oder ganzer Tag)
            b += 1440
        for m in range(a, b, 15):
            i = (m % 1440) // 15
            if arr[i] is not None:
                raise ValueError(f"Octopus-Zonen überlappen bei {(m % 1440) // 60:02d}:{m % 60:02d}")
            arr[i] = ct
    missing = [i for i, v in enumerate(arr) if v is None]
    if missing:
        i = missing[0]
        raise ValueError(f"Octopus-Zonen haben eine Lücke ab {i // 4:02d}:{(i % 4) * 15:02d}")
    return arr


class Tariffs:
    def __init__(self, cfg, db):
        self.cfg = cfg
        self.db = db
        self.tz = ZoneInfo(cfg["timezone"])
        self.vat = float(cfg["vat"])
        self.oct_q = build_octopus_quarters(cfg["octopus"]["zones"])
        self.oct_feed_in = float(cfg["octopus"]["feed_in_ct_kwh"])
        self._offset = None
        self.refresh_calibration()

    # --- Zeit ---
    def local(self, ts):
        return datetime.fromtimestamp(ts, self.tz)

    # --- Octopus ---
    def octopus_ct(self, ts):
        loc = self.local(ts)
        return self.oct_q[(loc.hour * 60 + loc.minute) // 15]

    # --- Tibber ---
    def refresh_calibration(self):
        cal = self.db.kv_get("tibber_calib")
        if cal:
            self._offset = float(cal["offset"])
        else:
            self._offset = float(self.cfg["tibber"]["offset_ct_gross"])
        self.calibrated = bool(cal)
        self.calib_info = cal

    def tibber_ct(self, ts, spot_eur_mwh, api_total_ct):
        """Brutto-Endpreis ct/kWh: echter Tibber-Preis, sonst aus Börsenpreis modelliert."""
        if api_total_ct is not None:
            return api_total_ct
        if spot_eur_mwh is None:
            return None
        return spot_eur_mwh / 10.0 * (1 + self.vat) + self._offset

    def tibber_feed_in_ct(self, spot_eur_mwh):
        mode = self.cfg["tibber"]["feed_in"]
        if mode == "same_as_octopus":
            return self.oct_feed_in
        if mode == "spot":
            if spot_eur_mwh is None:
                return 0.0
            return max(0.0, spot_eur_mwh / 10.0 - float(self.cfg["tibber"]["feed_in_spot_fee_ct"]))
        return float(mode)
