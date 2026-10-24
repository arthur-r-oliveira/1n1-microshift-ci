#!/usr/bin/env python3
"""Client for the replicated store (apps/replicated-store).

Writes records through the VIP at a steady rate, retrying each record (same
id) until it is acknowledged, and verifies afterwards that every acknowledged
record exists exactly once, in order, on both nodes.

Usable as a library (run_tests.py) or standalone:
    tools/store_client.py --vip 10.0.0.10 --nodes 10.0.0.1,10.0.0.2 --duration 30
"""
import argparse
import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
import uuid

PORT = 30500


def call(method, url, body=None, timeout=1.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def base(host):
    return f"http://{host}" if ":" in host else f"http://{host}:{PORT}"


def stats(host, timeout=2.0):
    code, body = call("GET", f"{base(host)}/stats", timeout=timeout)
    return body if code == 200 else None


def fetch_all(host):
    out, since = [], 0
    while True:
        code, body = call("GET", f"{base(host)}/records?since={since}&limit=1000", timeout=5.0)
        if code != 200:
            raise RuntimeError(f"{host}: /records returned {code}")
        batch = body.get("records", [])
        out += batch
        since += len(batch)
        if not batch or since >= body.get("last_seq", 0):
            return out


class Writer:
    """Sequential writer: one record in flight, retried until acknowledged."""

    def __init__(self, vip, rate=20.0, retry_s=30.0, timeout=1.0):
        self.url = f"{base(vip)}/records"
        self.interval = 1.0 / rate
        self.retry_s = retry_s
        self.timeout = timeout
        self.attempts = []  # dicts: t, id, ok, node, seq, epoch, replicated, error
        self.acked = {}     # id -> first ack attempt
        self.unacked = []   # ids given up on
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.n = 0

    def _write(self, rid):
        deadline = time.time() + self.retry_s
        while not self._stop.is_set() and time.time() < deadline:
            t = time.time()
            try:
                code, body = call("POST", self.url, {"id": rid, "value": self.n}, self.timeout)
                ok, err = code == 200, ("" if code == 200 else f"HTTP {code} {body.get('role', '')}".strip())
            except OSError as e:
                code, body, ok, err = None, {}, False, type(e).__name__
            a = {"t": t, "lat_ms": round((time.time() - t) * 1000, 1), "id": rid, "ok": ok,
                 "node": body.get("node") if ok else None,
                 "seq": body.get("seq"), "epoch": body.get("epoch"),
                 "replicated": body.get("replicated"), "error": err}
            with self._lock:
                self.attempts.append(a)
                if ok:
                    self.acked.setdefault(rid, a)
            if ok:
                return True
            time.sleep(min(self.interval, 0.1))
        return False

    def _run(self):
        next_t = time.monotonic()
        while not self._stop.is_set():
            if self._pause.is_set():
                time.sleep(0.05)
                next_t = time.monotonic()
                continue
            self.n += 1
            rid = str(uuid.uuid4())
            if not self._write(rid):
                with self._lock:
                    self.unacked.append(rid)
            next_t += self.interval
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_t = time.monotonic()

    def start(self):
        self._thread.start()
        return self

    def pause(self):
        self._pause.set()
        time.sleep(self.timeout + 0.2)

    def resume(self):
        self._pause.clear()

    def stop(self):
        self._stop.set()
        self._thread.join(self.retry_s + 5)

    def snapshot(self, since=0.0):
        with self._lock:
            return [a for a in self.attempts if a["t"] >= since]

    def latencies(self):
        """Round-trip times (ms) of acknowledged writes."""
        with self._lock:
            return [a["lat_ms"] for a in self.attempts if a["ok"]]

    def acked_ids(self, before=None):
        with self._lock:
            return {i for i, a in self.acked.items() if before is None or a["t"] < before}

    def served_by(self, node, window=3.0):
        """True when every attempt in the last `window` seconds was acked by `node`."""
        now = time.time()
        recent = [a for a in self.snapshot(now - window) if a["t"] <= now - self.timeout]
        return bool(recent) and all(a["ok"] and a["node"] == node for a in recent)

    def first_ack_from(self, node, since):
        return next((a for a in self.snapshot(since) if a["ok"] and a["node"] == node), None)

    def unavailability(self, since):
        """Longest stretch without an acknowledged write after `since` (seconds)."""
        oks = [a["t"] for a in self.snapshot(since - 5) if a["ok"]]
        fails = [a for a in self.snapshot(since) if not a["ok"]]
        if not fails:
            return 0.0
        start = max((t for t in oks if t < fails[0]["t"]), default=since)
        end = min((t for t in oks if t > fails[-1]["t"]), default=fails[-1]["t"])
        return round(end - start, 3)

    def timeline(self, start, end, bucket=0.1):
        rows, last = [], None
        for a in self.snapshot(start):
            if a["t"] > end:
                break
            b = round((a["t"] - start) / bucket) * bucket
            if b == last:
                continue
            rows.append([round(b, 2), 1 if a["ok"] else 0, a["node"] or ""])
            last = b
        return rows

    def transitions(self, t0, since):
        lines, last = [], None
        for a in self.snapshot(since):
            s = f"OK   acked by {a['node']} (epoch {a['epoch']})" if a["ok"] else f"FAIL {a['error']}"
            if s != last:
                lines.append(f"{a['t'] - t0:+8.2f}s  store-write     {s}")
                last = s
        return lines


def verify(acked_ids, hosts):
    """Check every node against the set of acknowledged ids."""
    logs = {label: fetch_all(h) for label, h in hosts.items()}
    out = {"acked": len(acked_ids), "nodes": {}}
    for label, recs in logs.items():
        ids = [r["id"] for r in recs]
        seen = set(ids)
        out["nodes"][label] = {
            "records": len(recs),
            "missing_acked": len(acked_ids - seen),
            "duplicates": len(ids) - len(seen),
            "out_of_order": sum(1 for i, r in enumerate(recs) if r["seq"] != i + 1),
            "ids_sha256": hashlib.sha256("\n".join(ids).encode()).hexdigest(),
        }
    labels = list(logs)
    out["identical"], out["divergence_index"] = None, None
    if len(labels) >= 2:
        a, b = ([r["id"] for r in logs[x]] for x in labels[:2])
        out["identical"] = a == b
        out["divergence_index"] = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y),
                                       None if len(a) == len(b) else min(len(a), len(b)))
    out["lost_acked"] = max(n["missing_acked"] for n in out["nodes"].values())
    out["duplicates"] = max(n["duplicates"] for n in out["nodes"].values())
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vip", required=True)
    ap.add_argument("--nodes", required=True, help="comma-separated node addresses (direct NodePort access)")
    ap.add_argument("--duration", type=float, default=30)
    ap.add_argument("--rate", type=float, default=20)
    args = ap.parse_args()
    w = Writer(args.vip, args.rate).start()
    time.sleep(args.duration)
    w.stop()
    time.sleep(1.5)  # let the replicator drain
    hosts = {f"node{i + 1:02d}": h for i, h in enumerate(args.nodes.split(","))}
    print(json.dumps(verify(w.acked_ids(), hosts), indent=1))
    print(f"attempts={len(w.attempts)} acked={len(w.acked)} unacked={len(w.unacked)}")


if __name__ == "__main__":
    main()
