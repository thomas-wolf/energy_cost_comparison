"""Minimaler HTTP/JSON-Helfer auf Basis von urllib (keine zusätzlichen Abhängigkeiten)."""
import json
import time
import urllib.error
import urllib.request


def http_json(url, method="GET", headers=None, body=None, timeout=30, retries_429=3):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Accept": "application/json", "User-Agent": "tarifvergleich/1.0"}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    for attempt in range(retries_429 + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries_429:
                wait = int(e.headers.get("Retry-After", "35") or 35)
                time.sleep(min(max(wait, 1), 120))
                continue
            detail = ""
            try:
                detail = e.read().decode("utf-8")[:200]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {e.code} von {url.split('?')[0]}: {detail}") from e
