"""Resource usage per layer on both nodes during a test run.

start() copies node_sampler.py to each node and runs it as a transient
systemd unit; collect() stops it, fetches the samples and returns the series
and per-layer summaries that results.json and the dashboard use.
"""
import json
import os
import subprocess
import time
from pathlib import Path

SAMPLER = Path(__file__).resolve().parent / "node_sampler.py"
REMOTE = "/run/ci-sampler"
METRICS = ("cpu_m", "mem_mb", "io_r", "io_w")
# The KVM lab's hosts are ssh_config aliases: LAB_SSH_CONFIG names that file.
SSH_CONFIG = ["-F", os.environ["LAB_SSH_CONFIG"]] if os.environ.get("LAB_SSH_CONFIG") else []


def _ssh(host, cmd, stdin=None, timeout=60):
    return subprocess.run(["ssh", *SSH_CONFIG, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=no",
                           f"root@{host}", cmd], input=stdin, capture_output=True, text=True, timeout=timeout)


def start(hosts, interval=5.0):
    """hosts: {label: ssh host}. Returns the unit name (or None if it failed)."""
    unit = f"ci-sampler-{int(time.time())}"
    ok = True
    for host in hosts.values():
        _ssh(host, f"cat > {REMOTE}.py", stdin=SAMPLER.read_text())
        r = _ssh(host, f"rm -f {REMOTE}.jsonl; systemd-run --unit={unit} --property=CPUWeight=10 "
                       f"$(command -v python3 || echo /usr/libexec/platform-python) {REMOTE}.py {REMOTE}.jsonl {interval}")
        ok = ok and r.returncode == 0
    return unit if ok else None


def _stats(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return None
    s = sorted(xs)
    return {"avg": round(sum(xs) / len(xs), 1), "p95": round(s[int(0.95 * (len(s) - 1))], 1), "max": round(s[-1], 1)}


def summarize(lines, t0):
    head = next((x for x in lines if x.get("type") == "head"), {})
    samples = [x for x in lines if "layers" in x]
    layers = sorted({k for s in samples for k in s["layers"]})
    nics = sorted({k for s in samples for k in s.get("net", {})})
    series = {"t": [round(s["t"] - t0, 1) for s in samples],
              "layers": {lay: {m: [s["layers"].get(lay, {}).get(m) for s in samples] for m in METRICS}
                         for lay in layers},
              "net": {n: {"rx": [s.get("net", {}).get(n, [None, None])[0] for s in samples],
                          "tx": [s.get("net", {}).get(n, [None, None])[1] for s in samples]} for n in nics}}
    summary = {lay: {m: _stats(series["layers"][lay][m]) for m in METRICS} for lay in layers}
    net = {n: {"rx": _stats(series["net"][n]["rx"]), "tx": _stats(series["net"][n]["tx"])} for n in nics}
    storage = [s for s in samples if "fs" in s]
    return {"ncpu": head.get("ncpu"), "mem_total_mb": head.get("mem_total_mb"), "interval_s": head.get("interval_s"),
            "samples": len(samples), "series": series, "summary": summary, "net": net,
            "fs": storage[-1]["fs"] if storage else None,
            "vg_start": storage[0].get("vg") if storage else None, "vg_end": storage[-1].get("vg") if storage else None}


def collect(hosts, unit, t0):
    """Stop the samplers and return {label: summary} (missing nodes are skipped)."""
    out = {}
    for label, host in hosts.items():
        _ssh(host, f"systemctl stop {unit}")
        r = _ssh(host, f"cat {REMOTE}.jsonl; rm -f {REMOTE}.jsonl {REMOTE}.py", timeout=120)
        lines = []
        for ln in r.stdout.splitlines():
            try:
                lines.append(json.loads(ln))
            except ValueError:
                continue
        if lines:
            out[label] = summarize(lines, t0)
    return out
