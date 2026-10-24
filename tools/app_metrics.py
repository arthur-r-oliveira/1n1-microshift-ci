"""Application metrics during a test run.

Poller reads the store's /stats and the PLC's /status on both nodes every
second (direct node addresses, so a node that lost the VIP is still seen).
summarize() turns the polls into per node and app series (replication lag,
time since the last successful peer sync, replication round trip, writes per
second, whether the instance is active) plus percentile summaries, and adds the
client-side latencies the test clients recorded.
"""
import json
import threading
import time
import urllib.request

STORE_PORT = 30500
PLC_ROLE_PORT = 30485
SERIES = ("lag", "peer_sync_age_s", "repl_rtt_ms", "writes_per_s", "active")


def _get(url, timeout=0.8):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return None


class Poller:
    def __init__(self, hosts, interval=2.0):
        """hosts: {label: node address}."""
        self.hosts = hosts
        self.interval = interval
        self.rows = []  # (t, label, app, status dict or None)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.is_set():
            t = time.time()
            for label, ip in self.hosts.items():
                self.rows.append((t, label, "store", _get(f"http://{ip}:{STORE_PORT}/stats")))
                self.rows.append((t, label, "plc", _get(f"http://{ip}:{PLC_ROLE_PORT}/status")))
            self._stop.wait(max(0.0, self.interval - (time.time() - t)))

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(10)


def stats(values):
    v = sorted(x for x in values if isinstance(x, (int, float)))
    if not v:
        return None
    q = lambda p: round(v[min(len(v) - 1, int(p * (len(v) - 1) + 0.5))], 2)  # noqa: E731
    return {"n": len(v), "p50": q(0.5), "p95": q(0.95), "p99": q(0.99), "max": round(v[-1], 2),
            "avg": round(sum(v) / len(v), 2)}


def _point(app, s, prev, dt):
    """One sample of the series for an app status (None when unreachable)."""
    if not s:
        return {k: None for k in SERIES}
    lag = s.get("lag") if app == "store" else (s.get("last_seq") or 0) - (s.get("peer_acked_seq") or 0)
    wps = None
    if prev and dt > 0 and s.get("writes") is not None and prev.get("writes") is not None:
        wps = round(max(0, s["writes"] - prev["writes"]) / dt, 2)
    return {"lag": lag, "peer_sync_age_s": s.get("peer_sync_age_s"), "repl_rtt_ms": s.get("repl_rtt_ms"),
            "writes_per_s": wps, "active": 1 if s.get("role") == "ACTIVE" else 0}


def summarize(rows, t0, client_latency, interval=2.0):
    """Series and summaries for results.json. client_latency: {name: [ms, ...]}."""
    series, last = {}, {}
    for t, label, app, s in rows:
        key = f"{label}/{app}"
        ser = series.setdefault(key, {"t": [], **{k: [] for k in SERIES}})
        prev_t, prev = last.get(key, (None, None))
        p = _point(app, s, prev, (t - prev_t) if prev_t else 0)
        ser["t"].append(round(t - t0, 1))
        for k in SERIES:
            ser[k].append(p[k])
        if s:
            last[key] = (t, s)
    server = {key: {k: stats(ser[k]) for k in ("lag", "peer_sync_age_s", "repl_rtt_ms", "writes_per_s")}
              for key, ser in series.items()}
    final = {key: {k: s.get(k) for k in ("writes", "repl_calls", "conflicts", "discarded", "setpoint_conflicts")
                   if s.get(k) is not None} for key, (_, s) in last.items()}
    return {"interval_s": interval, "series": series, "server": server, "final": final,
            "client": {name: stats(v) for name, v in client_latency.items()}}
