#!/usr/bin/env python3
"""Client-side failover probe.

Polls the VIP on a fixed schedule (default every 100 ms) for each target and
records whether the request succeeded and which node answered. Requests run in
a thread pool, so a request hanging until its timeout does not delay the next
sample: each sample is timestamped with the moment it was *sent*.

Usable as a library (run_tests.py) or standalone:
    tools/probe.py --vip 10.0.0.10 --duration 60 --csv out.csv
"""
import argparse
import concurrent.futures
import csv
import http.client
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass

NODE_RE = re.compile(rb"node=(\S+)")


@dataclass(frozen=True)
class Target:
    name: str
    kind: str  # "http", "tcp", or "https-status" (e.g. the API's /readyz)
    host: str
    port: int
    host_header: str | None = None
    path: str = "/"


@dataclass
class Sample:
    t: float
    target: str
    ok: bool
    node: str | None
    latency_ms: float
    error: str = ""


def default_targets(vip, route_host):
    return [
        Target("route-http", "http", vip, 80, route_host),
        Target("nodeport-http", "http", vip, 30080),
        Target("nodeport-tcp", "tcp", vip, 30400),
    ]


# The API server's serving cert is signed by MicroShift's own CA; /readyz is
# readable anonymously and carries no secrets, so the cert isn't verified.
_INSECURE_TLS = ssl.create_default_context()
_INSECURE_TLS.check_hostname = False
_INSECURE_TLS.verify_mode = ssl.CERT_NONE


def status_ok(status, body):
    """https-status targets: OK means HTTP 200 with a body starting 'ok'."""
    return status == 200 and body.strip().startswith(b"ok")


def sample_once(target, timeout):
    start = time.time()
    node, err = None, ""
    try:
        if target.kind == "https-status":
            conn = http.client.HTTPSConnection(target.host, target.port, timeout=timeout, context=_INSECURE_TLS)
            try:
                conn.request("GET", target.path)
                resp = conn.getresponse()
                body = resp.read(512)
            finally:
                conn.close()
            if status_ok(resp.status, body):
                node = target.name
            else:
                err = f"HTTP {resp.status}"
            return Sample(start, target.name, not err, node, (time.time() - start) * 1000, err)
        if target.kind == "http":
            conn = http.client.HTTPConnection(target.host, target.port, timeout=timeout)
            try:
                headers = {"Host": target.host_header} if target.host_header else {}
                conn.request("GET", "/", headers=headers)
                resp = conn.getresponse()
                body = resp.read(512)
                if resp.status != 200:
                    err = f"HTTP {resp.status}"
            finally:
                conn.close()
        else:
            with socket.create_connection((target.host, target.port), timeout=timeout) as s:
                s.settimeout(timeout)
                body = s.recv(512)
        m = NODE_RE.search(body)
        if m:
            node = m.group(1).decode()
        elif not err:
            err = "no node in response"
    except (OSError, http.client.HTTPException) as e:
        err = type(e).__name__
    ok = node is not None and not err
    return Sample(start, target.name, ok, node, (time.time() - start) * 1000, err)


class Prober:
    def __init__(self, targets, interval=0.1, timeout=1.0):
        self.targets = targets
        self.interval = interval
        self.timeout = timeout
        self.samples = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(8, int(len(targets) * (timeout / interval + 2))))
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _record(self, fut):
        with self._lock:
            self.samples.append(fut.result())

    def _run(self):
        next_tick = time.monotonic()
        while not self._stop.is_set():
            for t in self.targets:
                self._pool.submit(sample_once, t, self.timeout).add_done_callback(self._record)
            next_tick += self.interval
            delay = next_tick - time.monotonic()
            if delay > 0:
                self._stop.wait(delay)
            else:
                next_tick = time.monotonic()

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join()
        self._pool.shutdown(wait=True)

    def snapshot(self, target=None, since=0.0):
        with self._lock:
            out = [s for s in self.samples if s.t >= since and (target is None or s.target == target)]
        return sorted(out, key=lambda s: s.t)

    def recent_ok(self, node, window=1.0):
        """True when every target answered OK from `node` in the last `window` seconds."""
        now = time.time()
        for t in self.targets:
            # Only consider completed samples old enough to have finished.
            recent = [s for s in self.snapshot(t.name, now - window - self.timeout)
                      if s.t <= now - self.timeout]
            if not recent or not all(s.ok and s.node == node for s in recent[-max(1, int(window / self.interval)):]):
                return False
        return True


def analyze(samples, trigger, from_node, to_node):
    """Client-perceived impact of one disruption, for one target.

    downtime_s: time from the last good answer before the first failure to the
                first good answer after the last failure (0 if nothing failed).
    switch_s:   time from the trigger to the first good answer from `to_node`.
    """
    after = [s for s in samples if s.t >= trigger]
    failed = [s for s in after if not s.ok]
    downtime = 0.0
    if failed:
        first_fail, last_fail = failed[0].t, failed[-1].t
        before = [s for s in samples if s.ok and s.t < first_fail]
        after_ok = [s for s in samples if s.ok and s.t > last_fail]
        start = before[-1].t if before else trigger
        end = after_ok[0].t if after_ok else (after[-1].t if after else trigger)
        downtime = end - start
    switched = next((s for s in after if s.ok and s.node == to_node), None)
    return {
        "downtime_s": round(downtime, 3),
        "switch_s": round(switched.t - trigger, 3) if switched else None,
        "failed_samples": len(failed),
        "total_samples": len(after),
        "from_node": from_node,
        "to_node": to_node,
    }


def timeline(samples, start, end, bucket=0.1):
    """Downsample samples into compact rows for the dashboard: [t_rel, ok, node]."""
    rows, last = [], None
    for s in samples:
        if s.t < start or s.t > end:
            continue
        b = round((s.t - start) / bucket) * bucket
        if last is not None and b == last:
            continue
        rows.append([round(b, 2), 1 if s.ok else 0, s.node or ""])
        last = b
    return rows


def transitions(samples, t0):
    """Human-readable state changes per target: one line each time the outcome
    (answering node, or the error) changes. Times are relative to `t0`."""
    lines, last = [], {}
    for s in sorted(samples, key=lambda x: x.t):
        state = f"OK   answered by {s.node}" if s.ok else f"FAIL {s.error or 'no answer'}"
        if last.get(s.target) != state:
            lines.append(f"{s.t - t0:+8.2f}s  {s.target:14}  {state}")
            last[s.target] = state
    return lines


def write_csv(samples, path):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t", "target", "ok", "node", "latency_ms", "error"])
        for s in samples:
            w.writerow([f"{s.t:.3f}", s.target, int(s.ok), s.node or "", f"{s.latency_ms:.1f}", s.error])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vip", required=True)
    ap.add_argument("--route-host", default="failover-probe.apps.ci.local")
    ap.add_argument("--interval", type=float, default=0.1)
    ap.add_argument("--timeout", type=float, default=1.0)
    ap.add_argument("--duration", type=float, default=30)
    ap.add_argument("--csv")
    args = ap.parse_args()

    p = Prober(default_targets(args.vip, args.route_host), args.interval, args.timeout).start()
    last = {}
    try:
        end = time.time() + args.duration
        while time.time() < end:
            time.sleep(0.5)
            for t in p.targets:
                s = p.snapshot(t.name)
                if s:
                    cur = (s[-1].ok, s[-1].node)
                    if last.get(t.name) != cur:
                        print(f"{time.strftime('%H:%M:%S')} {t.name:14} ok={cur[0]} node={cur[1]}")
                        last[t.name] = cur
    except KeyboardInterrupt:
        pass
    p.stop()
    if args.csv:
        write_csv(p.snapshot(), args.csv)


if __name__ == "__main__":
    main()
