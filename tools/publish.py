#!/usr/bin/env python3
"""Add one results.json to the GitHub Pages site and refresh the run index.

    tools/publish.py results/results.json site/
    tools/publish.py --stub <stage> results/results.json   # a run that stopped before the tests

Runs that reached the tests are published, each stamped with the
test-definition version of its commit (tools/test_versions.json). A run that
stopped before the tests (verdict "error": lint, deploy or test job failed) is
only counted per stage in index["early_stops"]; its workflow logs are the
record. The shields.io badge files in data/badges/ are refreshed.
"""
import datetime
import functools
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
KEEP_RUNS = 500  # was ~1 week at 3 runs per hour; years at the weekly schedule
# Actions history before this was deleted in the Dec 2026 history rewrite, so
# the dashboard hides the run_url of older runs (the evidence stays published).
RUN_LOGS_SINCE = "2026-12-04T16:40:00+00:00"
BADGE_DAYS = 90  # ~13 runs at the weekly schedule

# Last line of defence for the public site: run_tests.py redacts, this refuses
# to publish anything that slipped through.
PRIVATE_IP_RE = re.compile(r"\b(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)(?:\.\d{1,3}){2,3}\b")
MAC_RE = re.compile(r"\b(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b", re.I)
LAB_ENV = ("NODE0_HOST", "NODE1_HOST", "VIP_ADDRESS", "VIP2_ADDRESS", "CLIENT_A_HOST", "CLIENT_B_HOST")


def lab_identifiers(environ=os.environ):
    """Hostnames (full, short, domain) and VIPs from the environment."""
    ids = set()
    for name in LAB_ENV:
        v = (environ.get(name) or "").strip()
        if not v:
            continue
        ids.add(v)
        if "." in v and not v.replace(".", "").isdigit():
            short, domain = v.split(".", 1)
            ids.update((short, domain))
    # The redaction labels themselves (a lab may name its hosts node01/node02).
    return {i for i in ids if len(i) >= 4 and i not in ("node01", "node02")}


def leaks(text, environ=os.environ):
    """Lab identifiers found in `text`; empty when it is safe to publish."""
    found = set(PRIVATE_IP_RE.findall(text)) | set(MAC_RE.findall(text))
    found |= {i for i in lab_identifiers(environ)
              if re.search(rf"(?<![\w.-]){re.escape(i)}(?![\w-])", text)}
    return sorted(found)


def stub(stage, environ=os.environ):
    """Minimal results for a run that stopped before the tests (verdict "error")."""
    run_id = environ.get("GITHUB_RUN_ID") or datetime.datetime.now(datetime.timezone.utc).strftime("local-%Y%m%d%H%M%S")
    url = (f"{environ.get('GITHUB_SERVER_URL')}/{environ.get('GITHUB_REPOSITORY')}/actions/runs/{run_id}"
           if environ.get("GITHUB_RUN_ID") else None)
    return {"schema": 1, "run_id": run_id, "run_number": environ.get("GITHUB_RUN_NUMBER"), "run_url": url,
            "sha": environ.get("GITHUB_SHA"), "ref": environ.get("GITHUB_REF_NAME"),
            "event": environ.get("GITHUB_EVENT_NAME", "manual"),
            "started": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "verdict": "error", "failed_stage": stage, "environment": {}, "tests": [],
            "replication_mode": environ.get("REPLICATION_MODE") or None,
            "errors": [f"the {stage} job failed, so no tests ran; see the workflow run"]}


@functools.lru_cache(maxsize=None)
def _is_ancestor(commit, sha):
    r = subprocess.run(["git", "-C", str(REPO), "merge-base", "--is-ancestor", commit, sha], capture_output=True)
    return {0: True, 1: False}.get(r.returncode)  # None: unknown commit (shallow clone, foreign sha)


def tests_version(sha, versions=None):
    """Test-definition version of a commit, or None when it can't be told."""
    versions = versions or json.loads((REPO / "tools" / "test_versions.json").read_text())["versions"]
    if not sha:
        return None
    for v in sorted(versions, key=lambda x: -x["version"]):
        if v["since"] is None:
            return v["version"]
        known = _is_ancestor(v["since"], sha)
        if known is None:
            return None
        if known:
            return v["version"]
    return None


def badges(idx, now=None, days=7):
    """shields.io endpoint files: pass rate over `days` (current test version) and the last run."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cur = max((x.get("tests_version") or 0 for x in idx["runs"]), default=0)
    recent = [x for x in idx["runs"] if (x.get("tests_version") or 0) == cur
              and datetime.datetime.fromisoformat(x["started"]) >= now - datetime.timedelta(days=days)]
    ok = sum(x["verdict"] == "pass" for x in recent)
    rate = ok / len(recent) if recent else None
    color = "lightgrey" if rate is None else "brightgreen" if rate >= 0.98 else "yellow" if rate >= 0.9 else "red"
    out = {"pass-rate": {"schemaVersion": 1, "label": f"lab pass rate ({days} d)", "color": color,
                         "message": f"{round(100 * rate)}% of {len(recent)} runs" if recent else "no runs"}}
    last = idx["runs"][-1] if idx["runs"] else None
    out["last-run"] = {"schemaVersion": 1, "label": "last lab run",
                       "message": f"{last['verdict']} #{last.get('run_number') or last['run_id']}" if last else "none",
                       "color": {"pass": "brightgreen", "fail": "red", "error": "orange"}.get(
                           (last or {}).get("verdict"), "lightgrey")}
    t05 = sorted(x["tests"]["T05"]["v"] for x in recent if isinstance(x.get("tests", {}).get("T05", {}).get("v"), (int, float)))
    if t05:
        out["failover"] = {"schemaVersion": 1, "label": "planned failover (median)", "color": "blue",
                           "message": f"{t05[len(t05) // 2]:.1f} s to Node 02"}
    return out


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
        "failed_stage": r.get("failed_stage"), "tests_version": tests_version(r.get("sha")),
        "downtime_s": metrics,
        "failback_s": tests.get("T08", {}).get("value"),
        "microshift": (r.get("environment") or {}).get("microshift"),
        "keepalived": (r.get("environment") or {}).get("keepalived"),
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
        # T26 (client-side failover): island A's longest write gap after node 01's
        # loss, and the same event through the VIP.
        "direct": {k: v for k, v in {
            "gap_s": ((r.get("direct") or {}).get("T26a_A") or {}).get("write_gap_s"),
            "vip_rto_s": ((r.get("direct") or {}).get("vip") or {}).get("rto_s"),
            "split_gap_s": ((r.get("direct") or {}).get("T26d_B") or {}).get("write_gap_s"),
            "lost": sum(((r.get("direct") or {}).get("lost_total") or {}).values()) if r.get("direct") else None,
        }.items() if v is not None},
        # T27 (prp0 deployed): packets lost per single-LAN cut, and shadow VRRP
        # transitions across both single-LAN cuts (0 expected).
        "prp_enabled": bool(r.get("prp_enabled")),
        "prp": {k: v for k, v in {
            "ping_lost_a": ((r.get("prp") or {}).get("T27a") or {}).get("ping_lost"),
            "ping_lost_b": ((r.get("prp") or {}).get("T27b") or {}).get("ping_lost"),
            "vrrp_changes_single_lan": sum(len(states) for t in ("T27a", "T27b")
                                           for states in (((r.get("prp") or {}).get(t) or {})
                                                          .get("vrrp_changes") or {}).values())
            if r.get("prp") else None,
        }.items() if v is not None},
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


def count_early_stop(idx, r):
    """Tally a run that stopped before the tests: per stage and the latest time, no per-run data."""
    e = idx.setdefault("early_stops", {"by_stage": {}, "last": None})
    stage = r.get("failed_stage") or "unknown"
    e["by_stage"][stage] = e["by_stage"].get(stage, 0) + 1
    if r.get("started") and (e["last"] is None or r["started"] > e["last"]):
        e["last"] = r["started"]


def main(results_path, site_dir):
    site = Path(site_dir)
    runs = site / "data" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    text = Path(results_path).read_text()
    found = leaks(text)
    if found:
        # Don't echo the values: the workflow log is public too.
        sys.exit(f"refusing to publish {results_path}: {len(found)} unredacted lab identifier(s) found")
    r = json.loads(text)

    idx_path = site / "data" / "index.json"
    idx = json.loads(idx_path.read_text()) if idx_path.exists() else {"runs": []}
    # Early stops published before Dec 2026 become counts too (one-time, idempotent).
    for x in [x for x in idx["runs"] if x["verdict"] == "error"]:
        count_early_stop(idx, x)
        (runs / f"{x['run_id']}.json").unlink(missing_ok=True)
    idx["runs"] = [x for x in idx["runs"] if x["verdict"] != "error" and x["run_id"] != r["run_id"]]
    if r.get("verdict") == "error":
        count_early_stop(idx, r)
        print(f"run {r['run_id']} stopped in {r.get('failed_stage')}: counted, not published")
    else:
        (runs / f"{r['run_id']}.json").write_text(json.dumps(r))
        idx["runs"].append(summary(r))
    idx["runs"].sort(key=lambda x: x["started"])
    for old in idx["runs"][:-KEEP_RUNS]:
        (runs / f"{old['run_id']}.json").unlink(missing_ok=True)
    idx["runs"] = idx["runs"][-KEEP_RUNS:]
    for x in idx["runs"]:  # backfill runs published before versions existed
        if x.get("tests_version") is None:
            x["tests_version"] = tests_version(x.get("sha"))
    # Latest known title per test id (shared by all runs in the index).
    idx["titles"] = {**idx.get("titles", {}), **{t["id"]: t["title"] for t in r.get("tests", [])}}
    idx["run_logs_since"] = RUN_LOGS_SINCE
    idx_path.write_text(json.dumps(idx, indent=1))
    (site / "data" / "badges").mkdir(exist_ok=True)
    for name, b in badges(idx, days=BADGE_DAYS).items():
        (site / "data" / "badges" / f"{name}.json").write_text(json.dumps(b))

    shutil.copy(REPO / "tools" / "findings.json", site / "data" / "findings.json")
    for f in (REPO / "dashboard").iterdir():
        shutil.copy(f, site / f.name)
    (site / ".nojekyll").touch()
    print(f"index: {len(idx['runs'])} runs, early stops {idx.get('early_stops', {}).get('by_stage', {})}")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--stub":
        Path(sys.argv[3]).parent.mkdir(parents=True, exist_ok=True)
        Path(sys.argv[3]).write_text(json.dumps(stub(sys.argv[2]), indent=1))
        print(f"wrote results for a run stopped at {sys.argv[2]}")
    elif len(sys.argv) == 3:
        main(*sys.argv[1:])
    else:
        sys.exit(__doc__)
