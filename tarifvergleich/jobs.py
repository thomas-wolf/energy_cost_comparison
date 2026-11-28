"""Einfacher Scheduler: je Job ein Thread, Status wird in der DB abgelegt."""
import logging
import threading
import time

log = logging.getLogger("jobs")


class Job:
    def __init__(self, name, fn, interval_s, align=False, offset_s=0, run_at_start=True, start_delay_s=5, quiet=False):
        self.name, self.fn, self.interval_s = name, fn, interval_s
        self.align, self.offset_s = align, offset_s
        self.run_at_start, self.start_delay_s = run_at_start, start_delay_s
        self.quiet, self._last_ok = quiet, True  # quiet: Status nur bei Fehler/Wechsel schreiben (schont die SD-Karte)
        self.event = threading.Event()


class Runner:
    def __init__(self, db, jobs):
        self.db = db
        self.jobs = {j.name: j for j in jobs}
        self._stop = threading.Event()

    def start(self):
        for j in self.jobs.values():
            threading.Thread(target=self._loop, args=(j,), name=f"job-{j.name}", daemon=True).start()

    def trigger(self, name):
        if name not in self.jobs:
            return False
        self.jobs[name].event.set()
        return True

    def _next_wait(self, j):
        now = time.time()
        if j.align:
            nxt = (now // j.interval_s + 1) * j.interval_s + j.offset_s
            return max(nxt - now, 1)
        return j.interval_s

    def _run(self, j):
        t0 = time.time()
        try:
            msg, ok = j.fn(), True
        except Exception as e:
            msg, ok = str(e), False
            log.warning("Job %s fehlgeschlagen: %s", j.name, e)
        changed = ok != j._last_ok
        j._last_ok = ok
        if j.quiet and ok and not changed and self.db.kv_get(f"job:{j.name}"):
            return
        self.db.kv_set(f"job:{j.name}", {"ok": ok, "msg": str(msg)[:500], "at": int(t0),
                                         "seconds": round(time.time() - t0, 1)})

    def _loop(self, j):
        time.sleep(j.start_delay_s)
        if j.run_at_start:
            self._run(j)
        while not self._stop.is_set():
            j.event.wait(timeout=self._next_wait(j))
            j.event.clear()
            self._run(j)
