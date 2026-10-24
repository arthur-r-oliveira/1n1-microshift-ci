#!/usr/bin/env python3
"""OPC-UA client for the simulated PLC (apps/opcua-plc), as a SCADA/MES would.

Connects through the VIP, subscribes at 100 ms to the production counter and
the server status, writes a setpoint every second through the WriteSetpoint
method (retrying the same value until acknowledged), and reconnects on its
own when the session breaks. From what it observed it computes, per event:

  RTO               fault injection -> first data change from the new server
  outage            last notification from the old server -> first from the new
  session recovery  connection loss detected -> new session established
  RPO (process)     counter increments lost across the switch (and in seconds)
  RPO (writes)      acknowledged setpoint writes missing on the new server

Library for run_tests.py, or standalone:
    tools/opcua_client.py --vip 10.0.0.10 --nodes 10.0.0.1,10.0.0.2 --duration 30
"""
import argparse
import asyncio
import json
import threading
import time

from asyncua import Client, ua

PORT = 30484
NS = "urn:1n1:plc"
RATE_HZ = 10  # PLC counter rate, for RPO in seconds


def url(host):
    return f"opc.tcp://{host}/" if ":" in host else f"opc.tcp://{host}:{PORT}/"


async def _session(host, timeout=3):
    c = Client(url(host), timeout=timeout)
    await c.connect()
    ns = await c.get_namespace_index(NS)
    return c, ns


async def _call(c, ns, method, arg):
    return await c.get_node(f"ns={ns};s=PLC").call_method(c.get_node(f"ns={ns};s=PLC.{method}"), arg)


def journal(host):
    """All setpoint journal entries held by the PLC on `host` (direct access)."""
    async def run():
        c, ns = await _session(host)
        try:
            out, since = [], 0
            while True:
                body = json.loads(await _call(c, ns, "GetJournal", ua.Variant(since, ua.VariantType.Int64)))
                out += body["entries"]
                since += len(body["entries"])
                if not body["entries"]:
                    return out, body["status"]
        finally:
            await c.disconnect()
    return asyncio.run(run())


class Watcher:
    """Background OPC-UA client (own asyncio loop in a thread)."""

    def __init__(self, vip, write_every=1.0, stale_after=0.5, first_value=1000.0):
        self.host = vip
        self.write_every = write_every
        self.stale_after = stale_after
        self.samples = []    # (t, counter, node, epoch, service_level)
        self.events = []     # (t, kind, detail): connected / lost / write-ok / write-fail
        self.acked = {}      # setpoint value id -> (t, node, seq)
        self.write_ms = []   # WriteSetpoint round trip (ms) of each acknowledged write
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._main()), daemon=True)
        self._cur = {"node": None, "epoch": None, "sl": None, "last": 0.0}
        self._paused = threading.Event()
        self._next_value = float(first_value)  # distinct ranges per client keep write ids unique

    # ---------------------------------------------------------------- loop
    def _event(self, kind, detail=""):
        with self._lock:
            self.events.append((time.time(), kind, detail))

    async def _main(self):
        while not self._stop.is_set():
            try:
                await self._session_loop()
            except Exception as e:
                self._event("lost", type(e).__name__)
            await asyncio.sleep(0.2)

    async def _session_loop(self):
        c = Client(url(self.host), timeout=1.5)
        await asyncio.wait_for(c.connect(), 2.0)
        try:
            ns = await c.get_namespace_index(NS)
            nodes = {n: c.get_node(f"ns={ns};s=PLC.{n}") for n in ("Counter", "Node", "Epoch")}
            sl = c.get_node(ua.ObjectIds.Server_ServiceLevel)
            watcher = self

            class Handler:
                def datachange_notification(self, node, val, data):
                    now = time.time()
                    if node == nodes["Node"]:
                        watcher._cur["node"] = val
                    elif node == nodes["Epoch"]:
                        watcher._cur["epoch"] = val
                    elif node == sl:
                        watcher._cur["sl"] = val
                    elif node == nodes["Counter"]:
                        watcher._cur["last"] = now
                        with watcher._lock:
                            watcher.samples.append((now, val, watcher._cur["node"], watcher._cur["epoch"],
                                                    watcher._cur["sl"]))

            sub = await c.create_subscription(100, Handler())
            await sub.subscribe_data_change([nodes["Node"], nodes["Epoch"], sl, nodes["Counter"]])
            self._cur["last"] = time.time()
            self._event("connected", "")
            next_write = time.time()
            while not self._stop.is_set():
                await asyncio.sleep(0.05)
                if time.time() - self._cur["last"] > self.stale_after:
                    raise TimeoutError("no data change")
                if time.time() >= next_write and not self._paused.is_set():
                    v = self._next_value
                    t_w = time.time()
                    try:
                        seq = await asyncio.wait_for(
                            _call(c, ns, "WriteSetpoint", ua.Variant(v, ua.VariantType.Double)), 1.0)
                        with self._lock:
                            self.acked[f"{v:.3f}"] = (time.time(), self._cur["node"], seq)
                            self.write_ms.append(round((time.time() - t_w) * 1000, 1))
                        self._next_value += 1.0
                        self._event("write-ok", f"{v:.0f}")
                    except asyncio.TimeoutError:
                        raise
                    except Exception as e:  # e.g. BadInvalidState while catching up: retry same value
                        self._event("write-fail", type(e).__name__)
                    next_write = time.time() + self.write_every
        finally:
            try:
                await asyncio.wait_for(c.disconnect(), 1.0)
            except Exception:
                pass

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(10)

    def pause_writes(self, settle=1.5):
        """Stop writing so journals can be compared without in-flight entries."""
        self._paused.set()
        time.sleep(settle)

    def resume_writes(self):
        self._paused.clear()

    # ------------------------------------------------------------- queries
    def snapshot(self, since=0.0):
        with self._lock:
            return [s for s in self.samples if s[0] >= since], [e for e in self.events if e[0] >= since]

    def served_by(self, node, window=3.0):
        samples, _ = self.snapshot(time.time() - window)
        return len(samples) >= window * 5 and all(s[2] == node for s in samples)

    def acked_ids(self, since=None, until=None):
        with self._lock:
            return {i for i, a in self.acked.items()
                    if (since is None or a[0] >= since) and (until is None or a[0] <= until)}

    def first_ack(self, since):
        with self._lock:
            ts = [a[0] for a in self.acked.values() if a[0] >= since]
        return min(ts) if ts else None

    def longest_gap(self, since, until):
        """Longest stretch without a data change in [since, until] (seconds)."""
        samples, _ = self.snapshot(since - 5)
        ts = [since] + [s[0] for s in samples if since <= s[0] <= until] + [until]
        before = [s[0] for s in samples if s[0] < since]
        if before:
            ts[0] = before[-1]
        return round(max(b - a for a, b in zip(ts, ts[1:])), 3)

    def metrics(self, t_trigger, from_node, to_node):
        samples, events = self.snapshot(t_trigger - 10)
        after_new = [s for s in samples if s[0] >= t_trigger and s[2] == to_node]
        first_new = after_new[0] if after_new else None
        before = [s for s in samples if s[2] == from_node and (first_new is None or s[0] < first_new[0])]
        last_old = before[-1] if before else None
        lost = [e for e in events if e[0] >= t_trigger and e[1] == "lost"]
        conn = [e for e in events if e[0] >= t_trigger and e[1] == "connected"]
        m = {"rto_s": None, "outage_s": None, "session_recovery_s": None, "rpo_increments": None, "rpo_s": None}
        if first_new:
            m["rto_s"] = round(first_new[0] - t_trigger, 3)
            if last_old:
                m["outage_s"] = round(first_new[0] - last_old[0], 3)
                inc = max(0, last_old[1] - (first_new[1] - 1)) if from_node != to_node else 0
                m["rpo_increments"] = int(inc)
                m["rpo_s"] = round(inc / RATE_HZ, 2)
        if lost and conn:
            reconnect = next((c for c in conn if c[0] > lost[0][0]), None)
            if reconnect:
                m["session_recovery_s"] = round(reconnect[0] - lost[0][0], 3)
        elif not lost:
            m["session_recovery_s"] = 0.0  # session survived (no reconnect needed)
        return m

    def timeline(self, start, end, bucket=0.1):
        """Rows [t_rel, ok, node] per 100 ms: ok when a data change arrived."""
        samples, _ = self.snapshot(start)
        rows, i, t = [], 0, start
        while t <= end:
            hit = None
            while i < len(samples) and samples[i][0] < t + bucket:
                hit = samples[i]
                i += 1
            rows.append([round(t - start, 2), 1 if hit else 0, (hit[2] or "") if hit else ""])
            t += bucket
        return rows

    def transitions(self, t0, since):
        samples, events = self.snapshot(since)
        merged = [(s[0], f"OK   data from {s[2]} (epoch {s[3]}, ServiceLevel {s[4]})") for s in samples]
        merged += [(e[0], {"connected": "SESSION established", "lost": f"SESSION lost ({e[2]})",
                           "write-ok": f"WRITE acked setpoint {e[2]}", "write-fail": f"WRITE rejected ({e[2]})"}[e[1]])
                   for e in events]
        lines, last = [], None
        for t, s in sorted(merged):
            if s != last or not s.startswith("OK"):
                lines.append(f"{t - t0:+8.2f}s  opcua           {s}")
            last = s
        return lines[-300:]


def verify_writes(acked_ids, hosts):
    """Acked setpoint writes present on each PLC, and whether journals match."""
    out, logs = {"acked": len(acked_ids), "nodes": {}}, {}
    for label, h in hosts.items():
        entries, status = journal(h)
        ids = [e["id"] for e in entries]
        logs[label] = ids
        out["nodes"][label] = {"entries": len(ids), "missing_acked": len(acked_ids - set(ids)),
                               "duplicates": len(ids) - len(set(ids)), "conflicts": status.get("conflicts", 0),
                               "role": status.get("role")}
    vals = list(logs.values())
    out["identical"] = (vals[0] == vals[1]) if len(vals) >= 2 else None
    # Converged: one journal is a prefix of the other, at most 2 entries behind
    # (a write still being replicated). Divergence means a conflict.
    if len(vals) >= 2:
        a, b = sorted(vals[:2], key=len)
        out["converged"] = b[:len(a)] == a and len(b) - len(a) <= 2
    else:
        out["converged"] = None
    out["writes_lost"] = max(n["missing_acked"] for n in out["nodes"].values())
    out["conflicts"] = max(n["conflicts"] for n in out["nodes"].values())
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vip", required=True)
    ap.add_argument("--nodes", help="comma-separated node addresses for journal verification")
    ap.add_argument("--duration", type=float, default=30)
    args = ap.parse_args()
    w = Watcher(args.vip).start()
    time.sleep(args.duration)
    w.stop()
    s, e = w.snapshot()
    print(f"data changes: {len(s)}, acked writes: {len(w.acked)}, "
          f"servers seen: {sorted({x[2] for x in s if x[2]})}, last counter: {s[-1][1] if s else None}")
    if args.nodes:
        hosts = {f"node{i + 1:02d}": h for i, h in enumerate(args.nodes.split(","))}
        print(json.dumps(verify_writes(w.acked_ids(), hosts), indent=1))


if __name__ == "__main__":
    main()
