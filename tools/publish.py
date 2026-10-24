#!/usr/bin/env python3
"""Add one results.json to the GitHub Pages site and refresh the run index.

    tools/publish.py results/results.json site/
"""
import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
KEEP_RUNS = 500  # ~1 week at 3 runs per hour


def summary(r):
    tests = {t["id"]: t for t in r["tests"]}
    counts = {}
    for t in r["tests"]:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    metrics = {}
    for tid in ("T05", "T06"):
        for name, m in tests.get(tid, {}).get("targets", {}).items():
            metrics[name] = m.get("downtime_s")
    return {
        "run_id": r["run_id"], "run_number": r.get("run_number"), "run_url": r.get("run_url"),
        "sha": r.get("sha"), "ref": r.get("ref"), "event": r.get("event"),
        "started": r["started"], "verdict": r["verdict"], "counts": counts,
        "downtime_s": metrics,
        "failback_s": tests.get("T08", {}).get("value"),
        "microshift": r["environment"].get("microshift"),
        "keepalived": r["environment"].get("keepalived"),
        "rtt_ms": r.get("client", {}).get("rtt_ms"),
        "store_lost": (r.get("store") or {}).get("lost"),
        # Per-test status/value for the overview (cross-run reliability).
        "tests": {t["id"]: {k: v for k, v in (("s", t["status"]), ("v", t.get("value")), ("u", t.get("unit")))
                            if v is not None} for t in r["tests"]},
        "store_catchup_s": (r.get("store") or {}).get("catchup_s"),
        "opcua_rto_failover_s": ((r.get("opcua") or {}).get("planned failover") or {}).get("rto_s"),
        "opcua_rto_failback_s": ((r.get("opcua") or {}).get("planned failback") or {}).get("rto_s"),
        "opcua_rto_nodeloss_s": ((r.get("opcua") or {}).get("node loss") or {}).get("rto_s"),
        "opcua_rpo_nodeloss_s": ((r.get("opcua") or {}).get("node loss") or {}).get("rpo_s"),
        "opcua_appfail_outage_s": ((r.get("opcua") or {}).get("application failure") or {}).get("outage_s"),
        "replication_mode": r.get("replication_mode") or "single-writer",
        "splitbrain": {k: v for k, v in (r.get("splitbrain") or {}).items()
                       if k in ("reconverged_after_s", "single_active_after_s", "segment_b_serving_after_s",
                                "plc_writes_lost", "plc_discarded", "store_lost", "store_discarded",
                                "setpoint_conflicts", "both_active_plc")},
        "resources": resource_summary(r),
        "app": app_summary(r),
    }


def app_summary(r):
    """Per run: client latency p95 and node01's (normally active) replication figures."""
    a = r.get("app_metrics") or {}
    c, srv = a.get("client") or {}, a.get("server") or {}
    p95 = lambda d: (d or {}).get("p95")  # noqa: E731
    mx = lambda d: (d or {}).get("max")  # noqa: E731
    out = {"store_write_p95_ms": p95(c.get("store_write")), "plc_write_p95_ms": p95(c.get("plc_write")),
           "probe_web_p95_ms": p95(c.get("probe:route-http"))}
    for app in ("store", "plc"):
        s = srv.get(f"node01/{app}") or {}
        out[f"{app}_lag_max"] = mx(s.get("lag"))
        out[f"{app}_repl_rtt_p95_ms"] = p95(s.get("repl_rtt_ms"))
    return {k: v for k, v in out.items() if v is not None}


def resource_summary(r):
    """Per node and layer: average and peak CPU (millicores) and memory (MB)."""
    out = {}
    for node, d in ((r.get("resources") or {}).get("nodes") or {}).items():
        out[node] = {layer: {"cpu": (m.get("cpu_m") or {}).get("avg"), "cpu_max": (m.get("cpu_m") or {}).get("max"),
                             "mem": (m.get("mem_mb") or {}).get("avg"), "mem_max": (m.get("mem_mb") or {}).get("max")}
                     for layer, m in (d.get("summary") or {}).items()}
    return out


def main(results_path, site_dir):
    site = Path(site_dir)
    runs = site / "data" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    r = json.loads(Path(results_path).read_text())
    (runs / f"{r['run_id']}.json").write_text(json.dumps(r))

    idx_path = site / "data" / "index.json"
    idx = json.loads(idx_path.read_text()) if idx_path.exists() else {"runs": []}
    idx["runs"] = [x for x in idx["runs"] if x["run_id"] != r["run_id"]] + [summary(r)]
    idx["runs"].sort(key=lambda x: x["started"])
    for old in idx["runs"][:-KEEP_RUNS]:
        (runs / f"{old['run_id']}.json").unlink(missing_ok=True)
    idx["runs"] = idx["runs"][-KEEP_RUNS:]
    # Latest known title per test id (shared by all runs in the index).
    idx["titles"] = {**idx.get("titles", {}), **{t["id"]: t["title"] for t in r["tests"]}}
    idx_path.write_text(json.dumps(idx, indent=1))

    shutil.copy(REPO / "tools" / "findings.json", site / "data" / "findings.json")
    for f in (REPO / "dashboard").iterdir():
        shutil.copy(f, site / f.name)
    (site / ".nojekyll").touch()
    print(f"published run {r['run_id']} ({len(idx['runs'])} runs in index)")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(*sys.argv[1:])
