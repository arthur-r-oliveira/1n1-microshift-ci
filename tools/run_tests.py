#!/usr/bin/env python3
"""Validate the claims in KCS 7127121 (How to achieve Redundancy and implement a
1+1 Keepalived Failover with MicroShift?) against the live 1+1 MicroShift +
Keepalived deployment.

Runs from the CI runner, which also plays the client role: it reaches the
nodes over SSH (as root) and measures failover through the VIP with probe.py.

Writes <results-dir>/results.json (consumed by the dashboard) plus raw
evidence (probe CSVs, keepalived journals) next to it.
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app_metrics  # noqa: E402
import probe  # noqa: E402
import resources  # noqa: E402
import store_client  # noqa: E402

try:
    import opcua_client  # noqa: E402  (needs asyncua; group 'opcua' is skipped without it)
except ImportError:
    opcua_client = None

REPO = Path(__file__).resolve().parent.parent
KCS = "KCS 7127121"
KCS_URL = "https://access.redhat.com/solutions/7127121"
# Optional local, uncommitted copy of the article; only used by the link check (T11).
LOCAL_COPY = "docs/1n1-blueprint.md"
KUBECONFIG = "/var/lib/microshift/resources/kubeadmin/kubeconfig"
OC = f"oc --kubeconfig {KUBECONFIG}"


def env(name, default=None):
    v = os.environ.get(name, "")
    return v if v else default


class Ctx:
    def __init__(self, args):
        self.node0 = env("NODE0_HOST")
        self.node1 = env("NODE1_HOST")
        self.vip = env("VIP_ADDRESS")
        if not (self.node0 and self.node1 and self.vip):
            sys.exit("NODE0_HOST, NODE1_HOST and VIP_ADDRESS must be set")
        self.vip_iface = env("VIP_INTERFACE", "ens224")
        self.route_host = env("ROUTE_HOST", "failover-probe.apps.ci.local")
        # Gate for T05/T06: time from the trigger to the first answer from
        # Node 02, close to the doc's claim (downtime is reported, not gated:
        # Node 01's pods keep serving after `systemctl stop microshift`).
        self.threshold = float(env("FAILOVER_THRESHOLD_S", "4"))
        self.claimed = float(env("FAILOVER_CLAIMED_S", "3"))
        self.interval = float(env("PROBE_INTERVAL_MS", "100")) / 1000
        self.check_interval = int(env("KEEPALIVED_CHECK_INTERVAL", "2"))
        self.deploy_method = env("APP_DEPLOY_METHOD", "argocd")
        # Public, redacted output (uploaded and published) vs raw evidence
        # (real hostnames/IPs), which stays on the runner.
        self.out = Path(args.results_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        raw = Path(os.path.expanduser(env("RAW_EVIDENCE_DIR", str(self.out / "raw"))))
        self.raw = raw / env("GITHUB_RUN_ID", time.strftime("local-%Y%m%d%H%M%S"))
        self.raw.mkdir(parents=True, exist_ok=True)
        self.extras = args.extras
        self.names = {}  # host -> MicroShift node name
        self.iface = {}  # host -> VRRP interface
        self.timelines = {}
        self.logs = {}  # event -> keepalived journals + probe transitions
        self.node_ip = {}  # host -> management IP (direct NodePort access)
        # Extra lab networks (lab/kvm/lab.yml -t up): host -> address on each.
        # Replication runs on "repl" when it exists; "isla"/"islb" carry T26's island clients.
        # "prp": prp0 (role prp), which carries only T27's own traffic.
        self.net_ip = {"repl": {}, "isla": {}, "islb": {}, "prp": {}}
        self.event_hook = None  # optional: t_client -> (summary lines, transition lines)
        self.store = {}  # stateful use case summary for the dashboard
        self.opcua = {}  # OPC-UA scenarios: RTO/RPO per scenario
        self.mode = env("REPLICATION_MODE", "single-writer")  # split-brain reconciliation under test
        self.splitbrain = {}  # T24 summary
        self.direct = {}  # T26 summary (client-side failover)
        self.prp = {}  # T27 summary (PRP LAN cuts, shadow VRRP instance + ping stream)
        self.events = []  # (name, t_client) of every disruption, for the resource charts
        self.latency = {"store_write": [], "plc_write": []}  # client-side round trips (ms)
        self.keepalived_conf = {}  # what T03 found rendered: LVS block present, config hash
        self.edge = {}  # T25 summary: API availability, PLC gap, VRRP changes


# ---------------------------------------------------------------- helpers

# The KVM lab's hosts are ssh_config aliases: LAB_SSH_CONFIG names that file.
SSH_CONFIG = ["-F", os.environ["LAB_SSH_CONFIG"]] if os.environ.get("LAB_SSH_CONFIG") else []


def ssh(host, cmd, timeout=120):
    r = subprocess.run(
        ["ssh", *SSH_CONFIG, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=no",
         f"root@{host}", cmd],
        capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def out(host, cmd, timeout=120):
    rc, so, se = ssh(host, cmd, timeout)
    if rc != 0:
        raise RuntimeError(f"{host}: `{cmd}` failed rc={rc}: {se or so}")
    return so


def wait_until(fn, timeout, step=1.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if fn():
                return True
        except Exception:
            pass
        time.sleep(step)
    return False


def vip_holders(ctx):
    held = []
    for h in (ctx.node0, ctx.node1):
        rc, so, _ = ssh(h, f"ip -4 -o addr show | grep -qw '{ctx.vip}'")
        if rc == 0:
            held.append(h)
    return held


def node_now(host):
    return float(out(host, "date +%s.%N"))


PRP_INSTANCE = "(VI_PRP)"  # keepalived's shadow instance on prp0 (T27)


def journal(host, since, unit="keepalived", include_prp=False):
    """Journal lines of `unit` since node-local epoch `since`, as (epoch, text).
    Lines of the shadow PRP instance are left out unless asked for: every other
    test reads state changes of the VIP instances only."""
    so = out(host, f"journalctl -u {unit} --since @{int(since) - 1} -o short-unix --no-pager")
    lines = []
    for ln in so.splitlines():
        if PRP_INSTANCE in ln and not include_prp:
            continue
        parts = ln.split(" ", 1)
        try:
            lines.append((float(parts[0]), parts[1] if len(parts) > 1 else ""))
        except ValueError:
            continue
    return lines


def first_line(lines, pattern, since):
    rx = re.compile(pattern)
    return next(((t, s) for t, s in lines if t >= since and rx.search(s)), None)


PRIVATE_IP_RE = re.compile(r"\b(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)(?:\.\d{1,3}){2,3}\b")
MAC_RE = re.compile(r"\b(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b", re.I)


class Redactor:
    """Replaces lab identifiers with stable labels in everything made public."""

    def __init__(self):
        self.pairs = []

    def add(self, secret, label):
        if secret and secret != label:
            self.pairs.append((secret, label))
            self.pairs.sort(key=lambda p: -len(p[0]))

    def __call__(self, text):
        for secret, label in self.pairs:
            text = text.replace(secret, label)
        text = MAC_RE.sub("<mac>", text)
        return PRIVATE_IP_RE.sub("<ip>", text)


REDACT = Redactor()


def save(ctx, name, text):
    (ctx.raw / name).write_text(text)
    (ctx.out / name).write_text(REDACT(text))


# Set by main()'s run() wrapper: the current test group and when the previous
# result was recorded (per-test duration for the JUnit report).
CURRENT = {"group": "-", "since": time.time()}


def result(tid, title, claim, doc, status, details="", value=None, unit=None, threshold=None,
           evidence=None, extra=None):
    now = time.time()
    r = {"id": tid, "title": title, "claim": claim, "doc": doc, "status": status, "details": details,
         "group": CURRENT["group"], "duration_s": round(now - CURRENT["since"], 2)}
    if doc == KCS:
        r["doc_url"] = KCS_URL
    CURRENT["since"] = now
    if value is not None:
        r["value"] = value
        r["unit"] = unit
    if threshold is not None:
        r["threshold"] = threshold
    if evidence:
        r["evidence"] = evidence
    if extra:
        r.update(extra)
    print(REDACT(f"[{status.upper():5}] {tid} {title} {details}"), flush=True)
    return r


def ensure_baseline(ctx, prober, timeout=420):
    """Both nodes healthy, VIP on node0, and node0 serving every target."""
    for h in (ctx.node0, ctx.node1):
        ssh(h, "systemctl is-active -q microshift || systemctl start microshift; "
               "systemctl is-active -q keepalived || systemctl start keepalived", timeout=300)
    ok = wait_until(lambda: vip_holders(ctx) == [ctx.node0] and prober.recent_ok(ctx.names[ctx.node0], 2.0),
                    timeout, 2)
    if not ok:
        raise RuntimeError(f"baseline not reached: VIP holders={vip_holders(ctx)}")
    # Let the backup's check script settle as well.
    wait_until(lambda: "BACKUP" in out(ctx.node1, "journalctl -u keepalived -n 20 --no-pager"), 30, 2)
    time.sleep(3)


def disruption(ctx, prober, name, trigger_cmd, from_host, to_host, wait_for_switch=True, settle=5.0,
               capture_garp=False):
    """Run `trigger_cmd` on `from_host` and measure the client-perceived impact."""
    garp = {}

    def tcpdump():
        rc, so, se = ssh(to_host, f"timeout 40 tcpdump -l -nn -i {ctx.vip_iface} -c 4 "
                                  f"'arp and arp[14:4] = 0x{ip_hex(ctx.vip)}' 2>&1", timeout=60)
        garp["out"] = so

    t_dump = None
    if capture_garp:
        t_dump = threading.Thread(target=tcpdump, daemon=True)
        t_dump.start()
        time.sleep(2)
    t_client = time.time()
    t_node = float(out(from_host, f"date +%s.%N; {trigger_cmd} </dev/null >/dev/null 2>&1 &",
                       timeout=60).splitlines()[0])
    to_node = ctx.names[to_host]
    switched = wait_until(lambda: prober.recent_ok(to_node, settle), 120, 0.5) if wait_for_switch else True
    if not wait_for_switch:
        time.sleep(settle)
    if t_dump:
        t_dump.join(45)
    per_target = {}
    for t in prober.targets:
        s = prober.snapshot(t.name, t_client - 5)
        per_target[t.name] = probe.analyze(s, t_client, ctx.names[from_host], to_node)
        ctx.timelines.setdefault(name, {})[t.name] = probe.timeline(s, t_client - 3, time.time())
    probe.write_csv(prober.snapshot(since=t_client - 5), ctx.raw / f"probe-{name}.csv")
    save(ctx, f"probe-{name}.csv", (ctx.raw / f"probe-{name}.csv").read_text())
    journals = record_event(ctx, prober, name, t_client, t_node, per_target)
    if garp.get("out"):
        save(ctx, f"tcpdump-garp-{name}.txt", garp["out"])
    return {"t_client": t_client, "t_node": t_node, "switched": switched, "targets": per_target,
            "garp": garp.get("out", ""), "journals": journals}


def ip_hex(ip):
    return "".join(f"{int(o):02x}" for o in ip.split("."))


def log_group(title, lines):
    """Print a collapsible group in GitHub Actions (plain header elsewhere)."""
    gha = env("GITHUB_ACTIONS") == "true"
    print(REDACT(f"::group::{title}" if gha else f"----- {title}"), flush=True)
    for ln in lines or ["(nothing logged)"]:
        print(REDACT(ln))
    if gha:
        print("::endgroup::", flush=True)


def record_event(ctx, prober, name, t_client, t_node, summary=None):
    """Collect keepalived journals (both nodes) and probe state changes for one
    disruption; save them as evidence, print them to the workflow log and keep
    them for the dashboard. Returns the raw journals keyed by host."""
    journals, kl = {}, {}
    ctx.events.append({"name": name, "t": t_client})
    for i, h in enumerate((ctx.node0, ctx.node1), 1):
        label = f"node{i:02d}"
        try:
            j = journal(h, t_node - 2)
        except Exception as e:  # node may be unreachable (e.g. link-loss test)
            j = [(t_node, f"(journal unavailable: {e})")]
        journals[h] = j
        save(ctx, f"journal-{name}-{label}.log", "\n".join(f"{t:.3f} {m}" for t, m in j))
        # Drop the "<host> " prefix journalctl adds; times relative to the trigger.
        kl[label] = [f"{t - t_node:+8.2f}s  {m.split(' ', 1)[1] if ' ' in m else m}" for t, m in j][-200:]
    pl = probe.transitions(prober.snapshot(since=t_client - 3), t_client)
    head = [f"event '{name}', t=0 is the trigger; probe interval {int(ctx.interval * 1000)} ms"]
    if ctx.event_hook:
        extra_head, extra_lines = ctx.event_hook(t_client)
        head += extra_head
        pl = sorted(pl + extra_lines, key=lambda ln: float(ln.strip().split("s", 1)[0]))
    if summary:
        head += [f"{k:14}  downtime {v['downtime_s']}s, failed samples {v['failed_samples']}, "
                 f"first answer from {v['to_node']} at {v['switch_s']}s" for k, v in summary.items()]
    log_group(f"[{name}] client probes", head + pl)
    for label, lines in kl.items():
        log_group(f"[{name}] keepalived {label}", lines)
    ctx.logs[name] = {"summary": head, "probe": pl[-300:], "keepalived": kl}
    return journals


# ------------------------------------------------------------------ tests

def t01_keepalived_source(ctx):
    ev, ok = [], True
    for h in (ctx.node0, ctx.node1):
        vendor = out(h, "rpm -q --qf '%{VENDOR}|%{NAME}-%{VERSION}-%{RELEASE}' keepalived")
        repo = out(h, "dnf -q repoquery --installed --qf '%{from_repo}' keepalived 2>/dev/null || "
                      "dnf info --installed keepalived | awk -F: '/From repo/{gsub(/ /,\"\",$2);print $2}'")
        good = vendor.startswith("Red Hat") and "appstream" in repo
        ok &= good
        ev.append(f"{ctx.names[h]}: {vendor} from {repo}")
    return result("T01", "Keepalived comes from the Red Hat distribution",
                  "supported provided all components — especially Keepalived — are used from the Red Hat distribution",
                  KCS, "pass" if ok else "fail", "; ".join(ev), evidence=ev)


def t02_independent_nodes(ctx):
    ev, ok = [], True
    for h in (ctx.node0, ctx.node1):
        nodes = out(h, f"{OC} get nodes -o name").split()
        ok &= len(nodes) == 1
        ev.append(f"{h.split('.')[0]}: {len(nodes)} node(s) {' '.join(nodes)}")
    return result("T02", "MicroShift instances are independent single-node clusters",
                  "MicroShift does not natively support multi-node clusters or clustered etcd",
                  KCS, "pass" if ok else "fail", "; ".join(ev), evidence=ev)


def t03_roles(ctx):
    conf = {h: out(h, "cat /etc/keepalived/keepalived.conf") for h in (ctx.node0, ctx.node1)}
    save(ctx, "keepalived-node01.conf", conf[ctx.node0])
    save(ctx, "keepalived-node02.conf", conf[ctx.node1])
    # Record what is rendered, not what was asked for: a string "false" once
    # rendered the LVS block (FAILURES.md #13).
    ctx.keepalived_conf = {
        "virtual_server": any(re.search(r"^\s*virtual_server\s", c, re.M) for c in conf.values()),
        "sha256": {ctx.names.get(h, h): hashlib.sha256(c.encode()).hexdigest()[:12] for h, c in conf.items()},
    }

    def grab(c, key):
        m = re.search(rf"^\s*{key}\s+(\S+)", c, re.M)
        return m.group(1) if m else None

    s0, p0 = grab(conf[ctx.node0], "state"), grab(conf[ctx.node0], "priority")
    s1, p1 = grab(conf[ctx.node1], "state"), grab(conf[ctx.node1], "priority")
    m = re.search(r"vrrp_script\s+(\S+)\s*{[^}]*interval\s+(\d+)", conf[ctx.node0], re.S)
    holders = vip_holders(ctx)
    checks = {
        "node01 MASTER/100": (s0, p0) == ("MASTER", "100"),
        "node02 BACKUP/99": (s1, p1) == ("BACKUP", "99"),
        "vrrp_script MicroShift_keepalived_check every 2s": bool(m) and m.group(1) == "MicroShift_keepalived_check"
                                                           and m.group(2) == "2",
        "VIP held by node01 only": holders == [ctx.node0],
    }
    ev = [f"{k}: {'ok' if v else 'NO'}" for k, v in checks.items()]
    return result("T03", "Node 01 is primary (100), Node 02 backup (99), VIP on Node 01",
                  "Node 01 is configured as ACTIVE with a higher priority (e.g., 100); Node 02 is configured as "
                  "BACKUP with a lower priority (e.g., 99)",
                  KCS, "pass" if all(checks.values()) else "fail", "; ".join(ev), evidence=ev)


def failover_tests(ctx, prober):
    """T04-T08 all come from one controlled failover + failback cycle."""
    res = []
    ensure_baseline(ctx, prober)
    ev = disruption(ctx, prober, "failover", "systemctl stop microshift", ctx.node0, ctx.node1,
                    capture_garp=True)
    j0, j1 = ev["journals"][ctx.node0], ev["journals"][ctx.node1]

    # T04: check script failure -> FAULT
    fault = first_line(j0, r"Entering FAULT STATE", ev["t_node"])
    script = first_line(j0, r"MicroShift_keepalived_check.*(returning 1|failed|exited)", ev["t_node"])
    limit = 2 * ctx.check_interval + 1
    if fault:
        lat = round(fault[0] - ev["t_node"], 2)
        # The claim is about the check script: a FAULT from anything else (a
        # link going down, track_interface) must not pass.
        by_script = bool(script) and script[0] <= fault[0]
        status = "pass" if lat <= limit and by_script else "fail"
        details = (f"FAULT {lat}s after `systemctl stop microshift` (limit {limit}s); "
                   f"caused by the check script: {'yes' if by_script else 'NO'}")
    else:
        lat, status, details = None, "fail", "no 'Entering FAULT STATE' in node01 journal"
    res.append(result("T04", "Failing health check puts Node 01 into FAULT state",
                      "This script failing (exiting with status 1) is enough to trigger a failover … Node 01 enters "
                      "FAULT STATE, removes its VIPs", KCS, status, details, lat, "s", limit,
                      evidence=[s for _, s in filter(None, [script, fault])]))

    # T05 / T06: client-perceived failover time
    tg = ev["targets"]
    web = tg["route-http"]
    r5 = failover_result(ctx, "T05", "Web service (Route on port 80): Node 02 answers within threshold",
                         "approximately 3 seconds from the client's perspective for a simple web service",
                         web, ev["switched"])
    r5["targets"] = {"route-http": web}
    res.append(r5)
    np_worst = max((tg["nodeport-http"], tg["nodeport-tcp"]), key=lambda x: x["switch_s"] or float("inf"))
    r6 = failover_result(ctx, "T06", "NodePort traffic (HTTP and raw TCP): Node 02 answers within threshold",
                         "approximately 3 seconds from the client's perspective for a simple web service or client "
                         "NodePort", np_worst, ev["switched"])
    r6["targets"] = {k: tg[k] for k in ("nodeport-http", "nodeport-tcp")}
    res.append(r6)

    # T07: gratuitous ARP from the new master
    garp_j = first_line(j1, r"[Ss]ending gratuitous ARP", ev["t_node"])
    master = first_line(j1, r"Entering MASTER STATE", ev["t_node"])
    garp_pkts = [ln for ln in ev["garp"].splitlines() if "ARP" in ln and ctx.vip in ln]
    evidence = [s for _, s in filter(None, [master, garp_j])] + garp_pkts[:4]
    res.append(result("T07", "Backup takes the VIP and sends gratuitous ARPs",
                      "BACKUP Node 02 detects this, takes over the VIP, transitions to ACTIVE STATE, and sends "
                      "gratuitous ARPs to update network caches",
                      KCS, "pass" if master and (garp_j or garp_pkts) and vip_holders(ctx) == [ctx.node1]
                      else "fail",
                      f"MASTER on node02: {'yes' if master else 'no'}; GARP in journal: {'yes' if garp_j else 'no'}; "
                      f"GARP packets captured: {len(garp_pkts)}", evidence=evidence))

    # T08: failback when MicroShift returns
    fb = disruption(ctx, prober, "failback", "systemctl start microshift", ctx.node0, ctx.node0)
    # from_node for failback is node02 (who was serving)
    for v in fb["targets"].values():
        v["from_node"] = ctx.names[ctx.node1]
    worst = max(fb["targets"].values(), key=lambda x: x["downtime_s"])
    back = fb["switched"] and vip_holders(ctx) == [ctx.node0]
    status = "pass" if back and worst["downtime_s"] <= ctx.threshold else "fail"
    res.append(result("T08", "Service switches back to Node 01 when MicroShift is restarted",
                      "When MicroShift is restarted on the original ACTIVE node, service transparently switches back "
                      "to it", KCS, status,
                      f"VIP back on node01: {'yes' if back else 'no'}; worst downtime {worst['downtime_s']}s, "
                      f"switch-back {worst['switch_s']}s after start",
                      worst["downtime_s"], "s", ctx.threshold, extra={"targets": fb["targets"]}))
    return res


def failover_result(ctx, tid, title, claim, m, switched, doc=KCS):
    """Gate on the time until Node 02 answers. Client downtime is reported only:
    after `systemctl stop microshift` Node 01's pods keep answering until the
    VIP moves, so downtime understates what a real failure costs."""
    d, sw = m["downtime_s"], m["switch_s"]
    status = "pass" if switched and sw is not None and sw <= ctx.threshold else "fail"
    return result(tid, title, claim, doc, status,
                  f"first answer from node02 {sw}s after trigger (doc claims ~{ctx.claimed:g}s, threshold "
                  f"{ctx.threshold:g}s); client downtime {d}s ({m['failed_samples']} failed samples), planned stop "
                  f"with node01's pods still serving",
                  sw, "s", ctx.threshold, extra={"switch_s": sw, "downtime_s": d, "claimed": ctx.claimed})


def argo_diag(ctx, h, app="failover-probe"):
    """Why an Argo CD application isn't Synced/Healthy on one node: the resources
    that differ from Git, Argo CD's conditions and its last sync operation."""
    label = "node01" if h == ctx.node0 else "node02"
    jp = ("'{range .status.resources[?(@.status!=\"Synced\")]}resource {.kind} {.namespace}/{.name}: "
          "sync={.status} health={.health.status} {.health.message}{\"\\n\"}{end}"
          "{range .status.conditions[*]}condition {.type}: {.message}{\"\\n\"}{end}"
          "operation {.status.operationState.phase}: {.status.operationState.message}'")
    rc, so, se = ssh(h, f"{OC} -n openshift-gitops get application {app} -o jsonpath={jp}", timeout=60)
    lines = [ln for ln in (so if rc == 0 else f"(unavailable: {se[:200]})").splitlines() if ln.strip()]
    return [f"{label} {ln}" for ln in lines] or [f"{label}: no out-of-sync resources reported"]


def workload_diag(ctx, h, ns="failover-probe"):
    """Objects and recent events of a namespace, for a workload that didn't come back."""
    label = "node01" if h == ctx.node0 else "node02"
    rc, so, _ = ssh(h, f"{OC} -n {ns} get deploy,rs,pods -o wide --no-headers 2>&1 | head -20; "
                       f"{OC} -n {ns} get events --sort-by=.lastTimestamp 2>&1 | tail -15", timeout=60)
    return [f"{label} {ln}" for ln in so.splitlines() if ln.strip()]


def t09_gitops(ctx):
    if ctx.deploy_method != "argocd":
        return [result("T09", "GitOps keeps both nodes consistent",
                       "A GitOps agent can be implemented on both nodes to ensure applications are consistently "
                       "deployed", KCS, "skip", f"APP_DEPLOY_METHOD={ctx.deploy_method}")]
    q = (f"{OC} -n openshift-gitops get application failover-probe -o "
         "jsonpath='{.status.sync.status} {.status.health.status} {.status.sync.revision}'")

    def state(h):
        parts = out(h, q).split()
        return parts + [""] * (3 - len(parts))

    synced = wait_until(lambda: all(state(h)[:2] == ["Synced", "Healthy"] for h in (ctx.node0, ctx.node1)), 300, 5)
    s0, s1 = state(ctx.node0), state(ctx.node1)
    same = s0[2] and s0[2] == s1[2]
    ev = [f"node01: {' '.join(s0)}", f"node02: {' '.join(s1)}"]
    if not (synced and same):  # record what diverged, not only that it did
        for h, st in ((ctx.node0, s0), (ctx.node1, s1)):
            if st[:2] != ["Synced", "Healthy"]:
                ev += argo_diag(ctx, h)
    res = [result("T09", "Both nodes converge on the same Git revision via Argo CD",
                  "A GitOps agent can be implemented on both nodes to ensure applications are consistently deployed "
                  "and configured across independent MicroShift nodes", KCS,
                  "pass" if synced and same else "fail", "; ".join(ev), evidence=ev,
                  extra={"revision": s0[2]})]

    # Drift: delete the workload on node02 and expect Argo CD self-heal.
    t0 = time.time()
    out(ctx.node1, f"{OC} -n failover-probe delete deployment failover-probe --wait=false")
    healed = wait_until(lambda: ssh(ctx.node1, f"{OC} -n failover-probe rollout status deployment/failover-probe "
                                               "--timeout=5s")[0] == 0, 300, 3)
    took = round(time.time() - t0, 1)
    ev_b = [] if healed else argo_diag(ctx, ctx.node1) + workload_diag(ctx, ctx.node1)
    res.append(result("T09b", "Argo CD restores drift on a node (self-heal)",
                      "helps maintain configuration consistency, since clustered etcd is not feasible",
                      KCS, "pass" if healed else "fail",
                      f"deployment deleted on node02, restored in {took}s" if healed else "not restored in 300s",
                      took if healed else None, "s", evidence=ev_b))
    return res


def t10_simultaneous_maintenance(ctx, prober):
    ensure_baseline(ctx, prober)
    t_node = {}

    def restart(h):
        t_node[h] = float(out(h, "date +%s.%N; systemctl restart microshift", timeout=300).splitlines()[0])

    t_client = time.time()
    with concurrent.futures.ThreadPoolExecutor(2) as ex:
        list(ex.map(restart, (ctx.node0, ctx.node1)))
    recovered = wait_until(lambda: prober.recent_ok(ctx.names[ctx.node0], 3.0), 300, 1)
    faults = {h: first_line(journal(h, t_node[h]), r"Entering FAULT STATE", t_node[h]) for h in t_node}
    m = probe.analyze(prober.snapshot("route-http", t_client - 5), t_client,
                      ctx.names[ctx.node0], ctx.names[ctx.node0])
    ctx.timelines["maintenance"] = {
        t.name: probe.timeline(prober.snapshot(t.name, t_client - 3), t_client - 3, time.time())
        for t in prober.targets}
    record_event(ctx, prober, "maintenance", t_client, min(t_node.values()),
                 {t.name: probe.analyze(prober.snapshot(t.name, t_client - 5), t_client,
                                        ctx.names[ctx.node0], ctx.names[ctx.node0]) for t in prober.targets})
    both_fault = all(faults.values())
    if both_fault:
        status, note = "pass", "both nodes entered FAULT during the restart, as the doc warns"
    else:
        status = "warn"
        missed = [ctx.names[h] for h, f in faults.items() if not f]
        note = (f"check script did not catch the restart window on {', '.join(missed)} "
                f"(restart shorter than the {ctx.check_interval}s check interval or pods kept serving)")
    return result("T10", "Restarting MicroShift on both nodes at once causes an outage",
                  "The check script fails during this period — avoid running maintenance on both nodes "
                  "simultaneously", KCS, status,
                  f"{note}; client downtime {m['downtime_s']}s; recovered: {'yes' if recovered else 'no'}",
                  m["downtime_s"], "s")


LINK_RE = re.compile(r"\]\((https?://[^)\s]+)\)")
INTERNAL_HOSTS = ("docs.google.com", "redhat.atlassian.net", "issues.redhat.com", "source.redhat.com")


def t11_links(ctx):
    title = f"Links in {KCS} resolve"
    claim = "documentation links are valid and customer-accessible"
    if not (REPO / LOCAL_COPY).exists():
        # The article copy is not part of the repository; only checked where it exists.
        return [result("T11", title, claim, KCS, "skip", "no local copy of the article on this runner")]
    text = (REPO / LOCAL_COPY).read_text()
    urls = list(dict.fromkeys(LINK_RE.findall(text)))
    bad, internal, blocked, ev = [], [], [], []
    for u in urls:
        host = urllib.request.urlparse(u).hostname or ""
        if host in INTERNAL_HOSTS:
            # Never echo internal URLs; the host is enough to act on.
            internal.append(u)
            ev.append(f"INTERNAL link on {host}")
            continue
        code, final = check_url(u)
        redirected = final and final.rstrip("/") != u.rstrip("/")
        if code in (401, 403, 429):
            # docs.redhat.com and others reject automated clients; that
            # says nothing about the link itself.
            blocked.append(u)
        elif code is None or code >= 400:
            bad.append(u)
        ev.append(f"{code or 'ERR'} {u}" + (f" -> {final}" if redirected else ""))
    status = "fail" if bad else ("warn" if internal or blocked else "pass")
    return [result("T11", title, claim, KCS, status,
                   f"{len(urls)} links: {len(bad)} broken, {len(blocked)} not verifiable (bot protection), "
                   f"{len(internal)} internal-only", evidence=ev)]


def check_url(u):
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0 (1n1-microshift-ci link check)"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.geturl()
    except urllib.error.HTTPError as e:
        return e.code, e.geturl()
    except Exception:
        return None, None


def t12_extras(ctx, prober):
    res = []
    ensure_baseline(ctx, prober)
    ev = disruption(ctx, prober, "keepalived-stop", "systemctl stop keepalived", ctx.node0, ctx.node1)
    w = max(ev["targets"].values(), key=lambda x: x["downtime_s"])
    res.append(result("T12a", "Failover when keepalived itself stops on Node 01 (not in doc)",
                      "beyond the documented scenario", "-", "info",
                      f"worst downtime {w['downtime_s']}s", w["downtime_s"], "s"))
    ssh(ctx.node0, "systemctl start keepalived")

    ensure_baseline(ctx, prober)
    iface = ctx.vip_iface
    cmd = (f"systemd-run --on-active=1 --unit=ci-linkdown /bin/sh -c "
           f"'ip link set {iface} down; sleep 20; ip link set {iface} up'")
    ev = disruption(ctx, prober, "link-loss", cmd, ctx.node0, ctx.node1)
    w = max(ev["targets"].values(), key=lambda x: x["downtime_s"])
    res.append(result("T12b", "Failover when Node 01 loses the VIP NIC link for 20s (not in doc)",
                      "beyond the documented scenario", "-", "info",
                      f"worst downtime {w['downtime_s']}s (track_interface, not the health check)",
                      w["downtime_s"], "s"))
    time.sleep(25)
    ensure_baseline(ctx, prober)
    return res


# ------------------------------------------------------------ stateful

def store_hosts(ctx):
    return {"node01": ctx.node_ip[ctx.node0], "node02": ctx.node_ip[ctx.node1]}


def store_stats_lines(ctx):
    lines = []
    for label, ip in store_hosts(ctx).items():
        st = store_client.stats(ip) or {}
        lines.append(f"store {label}: role {st.get('role')} ({st.get('role_source')}), epoch {st.get('epoch')}, "
                     f"last_seq {st.get('last_seq')}, lag {st.get('lag')}, conflicts {st.get('conflicts')}, "
                     f"last catch-up {st.get('last_catchup_s')}s ok={st.get('last_catchup_ok')}")
    return lines


def wait_store_roles(ctx, active, timeout=90):
    """Wait until the store on `active` is ACTIVE (not catching up) and the other is STANDBY."""
    hosts = {ctx.node0: ctx.node_ip[ctx.node0], ctx.node1: ctx.node_ip[ctx.node1]}

    def ok():
        st = {h: store_client.stats(ip) for h, ip in hosts.items()}
        return all(st.values()) and all(
            st[h]["role"] == ("ACTIVE" if h == active else "STANDBY") and not st[h]["catching_up"] for h in st)
    return wait_until(ok, timeout, 1)


def converge(ctx, timeout=30):
    hosts = list(store_hosts(ctx).values())
    return wait_until(lambda: len({(store_client.stats(h) or {}).get("ids_sha256") for h in hosts}) == 1, timeout, 1)


def stateful_tests(ctx, prober):
    """T13-T16: application-level replication through failover and failback."""
    res, n0, n1 = [], ctx.names[ctx.node0], ctx.names[ctx.node1]
    ensure_baseline(ctx, prober)
    if not wait_store_roles(ctx, ctx.node0):
        raise RuntimeError("replicated store not ACTIVE on node01 / STANDBY on node02: " + "; ".join(
            store_stats_lines(ctx)))
    w = store_client.Writer(ctx.vip, rate=20).start()
    ctx.event_hook = lambda t0: (store_stats_lines(ctx), w.transitions(t0, t0 - 3))
    try:
        # T13: steady state
        t_start, max_lag = time.time(), 0
        while time.time() - t_start < 30:
            st = store_client.stats(ctx.node_ip[ctx.node0]) or {}
            max_lag = max(max_lag, st.get("lag") or 0)
            time.sleep(1)
        w.pause()
        converge(ctx, 10)
        v = store_client.verify(w.acked_ids(), store_hosts(ctx))
        w.resume()
        ok = v["identical"] and v["lost_acked"] == 0 and v["duplicates"] == 0 and max_lag <= 20
        res.append(result("T13", "Writes on the active node are replicated to the peer",
                          "For stateful applications in a 1+1 MicroShift setup, data replication and failover are "
                          "the application's responsibility", KCS, "pass" if ok else "fail",
                          f"{v['acked']} acked writes, both nodes identical: {v['identical']}, lost {v['lost_acked']}, "
                          f"duplicates {v['duplicates']}, max replication lag {max_lag} records (limit 20 = 1 s)",
                          max_lag, "records", 20))

        # T14: failover keeps acknowledged data
        ev = disruption(ctx, prober, "store-failover", "systemctl stop microshift", ctx.node0, ctx.node1)
        wait_until(lambda: w.served_by(n1, 3), 60, 0.5)
        fo_unavail = w.unavailability(ev["t_client"])
        acked_fo = w.acked_ids()
        ctx.timelines["store-failover"]["store-write"] = w.timeline(ev["t_client"] - 3, time.time())
        v = store_client.verify(acked_fo, {"node02": ctx.node_ip[ctx.node1]})
        st1 = store_client.stats(ctx.node_ip[ctx.node1]) or {}
        st0f = store_client.stats(ctx.node_ip[ctx.node0]) or {}
        lost, dup = v["nodes"]["node02"]["missing_acked"], v["nodes"]["node02"]["duplicates"]
        # Exactly one ACTIVE: the old primary must have stepped down.
        single = st1.get("role") == "ACTIVE" and st0f.get("role") == "STANDBY"
        ok = lost == 0 and dup == 0 and single
        res.append(result("T14", "Failover keeps every acknowledged write",
                          "data replication and failover are the application's responsibility, since there is no "
                          "shared storage and etcd is not replicated", KCS, "pass" if ok else "fail",
                          f"node02 {st1.get('role')} (epoch {st1.get('epoch')}), node01 {st0f.get('role')}; acked writes "
                          f"missing on node02 {lost}, duplicates {dup}; writes unavailable for {fo_unavail}s",
                          fo_unavail, "s", extra={"store": {"lost": lost, "duplicates": dup}}))

        # T15: failback catches up before serving
        time.sleep(10)  # node02 keeps taking writes
        ev = disruption(ctx, prober, "store-failback", "systemctl start microshift", ctx.node0, ctx.node0)
        wait_until(lambda: w.served_by(n0, 3), 90, 0.5)
        fb_unavail = w.unavailability(ev["t_client"])
        first = w.first_ack_from(n0, ev["t_client"])
        ctx.timelines["store-failback"]["store-write"] = w.timeline(ev["t_client"] - 3, time.time())
        w.pause()
        converge(ctx, 15)
        acked_all = w.acked_ids()
        v = store_client.verify(acked_all, store_hosts(ctx))
        st0 = store_client.stats(ctx.node_ip[ctx.node0]) or {}
        caught_up = False
        if first and ctx.mode == "islands":
            # Islands logs are ordered by timestamp, not by arrival: check the
            # catch-up completed and that node01 holds every earlier write.
            log0 = store_client.fetch_all(ctx.node_ip[ctx.node0])
            caught_up = bool(st0.get("last_catchup_ok")) and w.acked_ids(before=first["t"]) <= {r["id"] for r in log0}
        elif first:
            before = w.acked_ids(before=first["t"])
            log0 = store_client.fetch_all(ctx.node_ip[ctx.node0])
            caught_up = before <= {r["id"] for r in log0[:first["seq"] - 1]}
        ok = caught_up and v["identical"] and v["lost_acked"] == 0 and v["duplicates"] == 0
        res.append(result("T15", "Failback: Node 01 catches up from Node 02 before serving",
                          "When MicroShift is restarted on the original ACTIVE node, service transparently switches "
                          "back to it", KCS, "pass" if ok else "fail",
                          f"node01 had all earlier writes before its first ack: {caught_up}; catch-up "
                          f"{st0.get('last_catchup_s')}s; final logs identical: {v['identical']}, lost {v['lost_acked']}, "
                          f"duplicates {v['duplicates']}; writes unavailable for {fb_unavail}s",
                          st0.get("last_catchup_s"), "s"))
        ctx.store.update(acked=v["acked"], lost=v["lost_acked"], duplicates=v["duplicates"],
                         conflicts=max((store_client.stats(h) or {}).get("conflicts", 0)
                                       for h in store_hosts(ctx).values()),
                         max_lag_records=max_lag, failover_unavailable_s=fo_unavail,
                         failback_unavailable_s=fb_unavail, catchup_s=st0.get("last_catchup_s"),
                         unacked=len(w.unacked))
    finally:
        w.stop()
        ctx.latency["store_write"] += w.latencies()
        ctx.event_hook = None

    # T16: data survives a pod restart (LVMS PVC)
    ip0 = ctx.node_ip[ctx.node0]
    before = store_client.stats(ip0) or {}
    out(ctx.node0, f"{OC} -n replicated-store delete pod -l app=replicated-store --wait=false")
    time.sleep(3)
    back = wait_until(lambda: (store_client.stats(ip0) or {}).get("count") is not None, 120, 2)
    after = store_client.stats(ip0) or {}
    same = back and after.get("count") == before.get("count") and after.get("ids_sha256") == before.get("ids_sha256")
    res.append(result("T16", "Store data survives a pod restart (LVMS PVC)",
                      "applications keep their own state on node-local storage", "-", "pass" if same else "fail",
                      f"records before {before.get('count')}, after restart {after.get('count')}, same content: {same}"))
    ctx.store["restart_preserved"] = bool(same)
    wait_store_roles(ctx, ctx.node0, 60)
    return res


def t17_store_partition(ctx, prober):
    """Extra: cut replication between the stores for 20 s; writes continue, then converge."""
    ensure_baseline(ctx, prober)
    if not wait_store_roles(ctx, ctx.node0, 60):
        return result("T17", "Replication link loss: keep accepting, then catch up", "", "-", "skip",
                      "store roles not settled")
    w = store_client.Writer(ctx.vip, rate=20).start()
    t0 = time.time()
    for h, peer in ((ctx.node0, ctx.node1), (ctx.node1, ctx.node0)):
        rules = [f"PREROUTING -p tcp -s {ip} --dport 30500 -j DROP" for ip in peer_ips(ctx, peer)]
        add = "; ".join(f"iptables -t raw -I {r}" for r in rules)
        dele = "; ".join(f"iptables -t raw -D {r}" for r in rules)
        out(h, f"systemd-run --unit=ci-partition-{int(t0)} /bin/sh -c '{add}; sleep 20; {dele}'")
    max_lag = 0
    while time.time() - t0 < 22:
        max_lag = max(max_lag, (store_client.stats(ctx.node_ip[ctx.node0]) or {}).get("lag") or 0)
        time.sleep(1)
    w.pause()
    converged = converge(ctx, 30)
    took = round(time.time() - t0 - 20, 1)
    v = store_client.verify(w.acked_ids(), store_hosts(ctx))
    w.stop()
    ctx.latency["store_write"] += w.latencies()
    conflicts = max((store_client.stats(h) or {}).get("conflicts", 0) for h in store_hosts(ctx).values())
    return result("T17", "Replication link loss for 20 s: writes continue, peers converge after (not in doc)",
                  "availability first: acknowledge while the peer is unreachable, replicate later", "-", "info",
                  f"max lag {max_lag} records; converged {took}s after the link returned: {converged}; "
                  f"lost {v['lost_acked']}, duplicates {v['duplicates']}, conflicts {conflicts}",
                  max_lag, "records")


# --------------------------------------------------------------- OPC-UA

def plc_status(ctx, h, timeout=2.0):
    try:
        with urllib.request.urlopen(f"http://{ctx.node_ip[h]}:30485/status", timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return None


def plc_lines(ctx):
    out = []
    for i, h in enumerate((ctx.node0, ctx.node1), 1):
        st = plc_status(ctx, h) or {}
        out.append(f"plc node{i:02d}: role {st.get('role')}, ServiceLevel {st.get('sl')}, epoch {st.get('epoch')}, "
                   f"counter {st.get('counter')}, journal {st.get('last_seq')}, peer-acked {st.get('peer_acked_seq')}, "
                   f"conflicts {st.get('conflicts')}, last catch-up {st.get('last_catchup_s')}s ok={st.get('last_catchup_ok')}")
    return out


def wait_plc_roles(ctx, active, timeout=120):
    def ok():
        s0, s1 = plc_status(ctx, ctx.node0), plc_status(ctx, ctx.node1)
        if not (s0 and s1):
            return False
        want = {ctx.node0: "ACTIVE" if active == ctx.node0 else "STANDBY",
                ctx.node1: "ACTIVE" if active == ctx.node1 else "STANDBY"}
        return s0["role"] == want[ctx.node0] and s1["role"] == want[ctx.node1]
    return wait_until(ok, timeout, 1)


def opcua_hosts(ctx):
    return {"node01": ctx.node_ip[ctx.node0], "node02": ctx.node_ip[ctx.node1]}


def opcua_event(ctx, w, name, ev, from_host, to_host, settle=3.0):
    """Wait for the client to be served by `to_host`, then collect metrics."""
    to_node = ctx.names[to_host]
    wait_until(lambda: w.served_by(to_node, settle), 120, 0.5)
    m = w.metrics(ev["t_client"], ctx.names[from_host], to_node)
    ctx.timelines.setdefault(name, {})["opcua-data"] = w.timeline(ev["t_client"] - 3, time.time())
    return m


def prp_on(ctx):
    """prp0 is up with an address on both nodes (role prp)."""
    return all(h in ctx.net_ip["prp"] for h in (ctx.node0, ctx.node1))


def peer_ips(ctx, peer):
    """Every address replication can reach `peer` on: management, plus the
    replication network when the lab has one. A cut must cover all of them.
    prp0 is left out: it carries only T27's shadow traffic."""
    return [ctx.node_ip[peer]] + ([ctx.net_ip["repl"][peer]] if peer in ctx.net_ip["repl"] else [])


def isolate_cmd(iface, peer_ips, seconds, link_down):
    """Timed (systemd-run) cut, applied atomically on one node, of VRRP and of
    PLC/store replication in both directions (inbound from the peer, and pod
    egress to the peer, which passes PREROUTING from the OVN management port),
    optionally with the VIP NIC down: a node loss as seen by the peer.

    The cut goes in before the link goes down. The other way round, keepalived
    sees the link drop, enters FAULT and sends a priority-0 advert that the peer
    still receives, so the peer takes over after the skew time (~0.6 s) instead
    of the master-down interval (~3.6 s): a planned handoff, not a node loss."""
    ports = "30484,30485,30500"
    # VRRP runs on the management network, replication there or on the repl
    # network; both are dropped on every address.
    rules = []
    for ip in peer_ips:
        rules += [f"INPUT -p vrrp -s {ip} -j DROP", f"OUTPUT -p vrrp -d {ip} -j DROP",
                  f"-t raw PREROUTING -p tcp -s {ip} -m multiport --dports {ports} -j DROP",
                  f"-t raw PREROUTING -p tcp -d {ip} -m multiport --dports {ports} -j DROP"]
    add = "; ".join(f"iptables {r.replace('INPUT', '-I INPUT', 1).replace('OUTPUT', '-I OUTPUT', 1).replace('-t raw PREROUTING', '-t raw -I PREROUTING', 1)}" for r in rules)
    dele = "; ".join(f"iptables {r.replace('INPUT', '-D INPUT', 1).replace('OUTPUT', '-D OUTPUT', 1).replace('-t raw PREROUTING', '-t raw -D PREROUTING', 1)}" for r in rules)
    if link_down:
        add, dele = f"{add}; ip link set {iface} down", f"{dele}; ip link set {iface} up"
    return f"systemd-run --unit=ci-isolate-{int(time.time())} /bin/sh -c '{add}; sleep {seconds}; {dele}'"


def opcua_tests(ctx, prober):
    """T18-T21: simulated OPC-UA PLC with server-to-server replication."""
    if opcua_client is None:
        return [result("T18", "OPC-UA tests", "", "-", "skip", "asyncua not installed on the runner")]
    res, n0, n1 = [], ctx.names[ctx.node0], ctx.names[ctx.node1]
    # OPC-UA keeps long-lived sessions: RTO includes noticing the broken session
    # and reconnecting, on top of the VRRP switch.
    limit = float(env("OPCUA_RTO_LIMIT_S", "10"))
    ensure_baseline(ctx, prober)
    if not wait_plc_roles(ctx, ctx.node0):
        raise RuntimeError("PLC not ACTIVE on node01 / STANDBY on node02: " + "; ".join(plc_lines(ctx)))
    w = opcua_client.Watcher(ctx.vip).start()
    ctx.event_hook = lambda t0: (plc_lines(ctx), w.transitions(t0, t0 - 3))
    claim = ("For stateful applications in a 1+1 MicroShift setup, data replication and failover are the "
             "application's responsibility")
    try:
        wait_until(lambda: w.served_by(n0, 3), 60, 0.5)
        time.sleep(8)  # steady state: a few setpoint writes, hot-standby mirror
        st0, st1 = plc_status(ctx, ctx.node0) or {}, plc_status(ctx, ctx.node1) or {}
        mirror_lag = (st0.get("counter") or 0) - (st1.get("counter") or 0)

        # T18: planned failover
        ev = disruption(ctx, prober, "opcua-failover", "systemctl stop microshift", ctx.node0, ctx.node1)
        m = opcua_event(ctx, w, "opcua-failover", ev, ctx.node0, ctx.node1)
        v = opcua_client.verify_writes(w.acked_ids(), {"node02": ctx.node_ip[ctx.node1]})
        m.update(writes_lost=v["writes_lost"], conflicts=v["conflicts"], mirror_lag_increments=mirror_lag)
        ctx.opcua["planned failover"] = m
        ok = m["rto_s"] is not None and m["rto_s"] <= limit and m["rpo_increments"] == 0 and m["writes_lost"] == 0
        res.append(result("T18", "OPC-UA: planned failover keeps process state and writes",
                          claim, KCS, "pass" if ok else "fail",
                          f"RTO {m['rto_s']}s, outage {m['outage_s']}s, session recovery {m['session_recovery_s']}s, "
                          f"RPO {m['rpo_increments']} increments ({m['rpo_s']}s), writes lost {m['writes_lost']}, "
                          f"standby mirror lag before {mirror_lag}", m["rto_s"], "s", limit, extra={"opcua": m}))

        # T19: planned failback
        time.sleep(5)
        ev = disruption(ctx, prober, "opcua-failback", "systemctl start microshift", ctx.node0, ctx.node0)
        m = opcua_event(ctx, w, "opcua-failback", ev, ctx.node1, ctx.node0)
        w.pause_writes()
        v = opcua_client.verify_writes(w.acked_ids(), opcua_hosts(ctx))
        w.resume_writes()
        m.update(writes_lost=v["writes_lost"], conflicts=v["conflicts"], journals_identical=v["converged"])
        ctx.opcua["planned failback"] = m
        # Planned failback: Node 02 serves until Node 01's MicroShift is up
        # (~17 s), so the service interruption is the outage, not time-from-start.
        ok = (m["outage_s"] is not None and m["outage_s"] <= limit and m["rpo_increments"] == 0
              and m["writes_lost"] == 0 and v["converged"])
        res.append(result("T19", "OPC-UA: failback catches up over OPC-UA, no data lost",
                          "When MicroShift is restarted on the original ACTIVE node, service transparently switches "
                          "back to it", KCS, "pass" if ok else "fail",
                          f"outage {m['outage_s']}s (switch-back {m['rto_s']}s after MicroShift start), RPO "
                          f"{m['rpo_increments']} increments, writes lost {m['writes_lost']}, journals identical "
                          f"{v['converged']}, conflicts {v['conflicts']}", m["outage_s"], "s", limit,
                          extra={"opcua": m}))

        # T20: silent node loss: VRRP and replication cut, then VIP NIC down, 20 s
        ensure_baseline(ctx, prober)
        wait_plc_roles(ctx, ctx.node0, 60)
        wait_until(lambda: w.served_by(n0, 3), 60, 0.5)
        ev = disruption(ctx, prober, "opcua-nodeloss", isolate_cmd(ctx.vip_iface, peer_ips(ctx, ctx.node1), 20, True),
                        ctx.node0, ctx.node1)
        m = opcua_event(ctx, w, "opcua-nodeloss", ev, ctx.node0, ctx.node1)
        # A silent loss means Node 02 heard no priority-0 advert and waited out
        # the master-down interval (~3.6 s), as after a real crash.
        j1 = ev["journals"][ctx.node1]
        prio0 = first_line(j1, r"received priority 0 advertisement", ev["t_node"])
        master = first_line(j1, r"Entering MASTER STATE", ev["t_node"])
        m.update(priority0_seen=bool(prio0),
                 takeover_s=round(master[0] - ev["t_node"], 2) if master else None)
        time.sleep(25)  # isolation ends; node01 returns and takes the VIP back (preempt)
        wait_until(lambda: w.served_by(n0, 3), 120, 1)
        wait_plc_roles(ctx, ctx.node0, 60)
        w.pause_writes(3)
        v = opcua_client.verify_writes(w.acked_ids(), opcua_hosts(ctx))
        w.resume_writes()
        m.update(writes_lost=v["writes_lost"], conflicts=v["conflicts"], journals_identical=v["converged"])
        ctx.opcua["node loss"] = m
        ok = m["rto_s"] is not None and m["rto_s"] <= limit and not m["priority0_seen"]
        res.append(result("T20", "OPC-UA: silent node loss (no priority-0 advert), RTO and measured RPO",
                          claim, KCS, "pass" if ok else "fail",
                          f"node02 MASTER {m['takeover_s']}s after the cut (VRRP master-down ~3.6s), priority-0 advert "
                          f"received: {'YES, not a silent loss' if m['priority0_seen'] else 'no'}; "
                          f"RTO {m['rto_s']}s (limit {limit:g}s), outage {m['outage_s']}s, RPO {m['rpo_increments']} increments "
                          f"({m['rpo_s']}s) and {m['writes_lost']} writes lost, conflicts {m['conflicts']}, "
                          f"journals converged after recovery {v['converged']}", m["rto_s"], "s", limit,
                          extra={"opcua": m}))

        # T21: replication link cut (VIP stays), writes continue, peers converge
        ensure_baseline(ctx, prober)
        wait_plc_roles(ctx, ctx.node0, 60)
        t0 = time.time()
        for h, peer in ((ctx.node0, ctx.node1), (ctx.node1, ctx.node0)):
            rules = [f"PREROUTING -p tcp -s {ip} --dport 30484 -j DROP" for ip in peer_ips(ctx, peer)]
            add = "; ".join(f"iptables -t raw -I {r}" for r in rules)
            dele = "; ".join(f"iptables -t raw -D {r}" for r in rules)
            out(h, f"systemd-run --unit=ci-plc-cut-{int(t0)} /bin/sh -c '{add}; sleep 20; {dele}'")
        max_lag = 0
        while time.time() - t0 < 22:
            s0 = plc_status(ctx, ctx.node0) or {}
            max_lag = max(max_lag, (s0.get("last_seq") or 0) - (s0.get("peer_acked_seq") or 0))
            time.sleep(1)
        converged = wait_until(lambda: opcua_client.verify_writes(w.acked_ids(), opcua_hosts(ctx))["converged"],
                               30, 2)
        took = round(time.time() - t0 - 20, 1)
        w.pause_writes()
        v = opcua_client.verify_writes(w.acked_ids(), opcua_hosts(ctx))
        w.resume_writes()
        m = {"max_journal_lag": max_lag, "converged_after_s": took if converged else None,
             "writes_lost": v["writes_lost"], "conflicts": v["conflicts"]}
        ctx.opcua["replication link cut"] = m
        res.append(result("T21", "OPC-UA: replication link cut for 20 s, peers converge after",
                          "availability first: acknowledge while the peer is unreachable, replicate later", "-", "info",
                          f"max journal lag {max_lag} writes, converged {took}s after the link returned: {converged}, "
                          f"writes lost {v['writes_lost']}, conflicts {v['conflicts']}", max_lag, "writes",
                          extra={"opcua": m}))

        res.append(t22_plc_restart(ctx))
        res.append(t23_plc_app_failure(ctx, prober, w))
    finally:
        w.stop()
        ctx.latency["plc_write"] += w.write_ms
        ctx.event_hook = None
    return res


def plc_pod(h):
    return out(h, f"{OC} -n opcua-plc get pods -l app=opcua-plc -o jsonpath='{{.items[0].metadata.name}}'")


def wait_new_plc_pod(ctx, h, old, timeout=240):
    """Wait for a replacement PLC pod that is running and answering; return its name."""
    found = {}

    def ok():
        rc, so, _ = ssh(h, f"{OC} -n opcua-plc get pods -l app=opcua-plc -o jsonpath="
                           "'{range .items[*]}{.metadata.name} {.status.containerStatuses[0].ready}{\"\\n\"}{end}'")
        for ln in so.splitlines():
            name, _, ready = ln.partition(" ")
            if name and name != old and ready == "true" and plc_status(ctx, h):
                found["pod"] = name
                return True
        return False
    return found["pod"] if wait_until(ok, timeout, 2) else None


def t22_plc_restart(ctx):
    """The standby PLC's pod is deleted; its replacement must start from the PVC.
    Its first log line is written after reading the PVC and before any contact
    with the peer, so it shows what the volume held (not what replication refilled)."""
    h = ctx.node1
    before = plc_status(ctx, h) or {}
    old = plc_pod(h)
    out(h, f"{OC} -n opcua-plc delete pod {old} --wait=false")
    new = wait_new_plc_pod(ctx, h, old)
    line = ""
    if new:
        logs = out(h, f"{OC} -n opcua-plc logs {new} -c plc")
        line = next((ln for ln in logs.splitlines() if " start" in ln), "")
    m = re.search(r"counter (\d+), journal (\d+)", line)
    counter, entries = (int(m.group(1)), int(m.group(2))) if m else (None, None)
    ok = bool(m) and entries >= (before.get("last_seq") or 0) and counter >= (before.get("counter") or 0) * 0.9
    wait_plc_roles(ctx, ctx.node0, 60)
    return result("T22", "OPC-UA: PLC state survives a pod restart (LVMS PVC)",
                  "applications keep their own state on node-local storage", "-", "pass" if ok else "fail",
                  f"standby before restart: counter {before.get('counter')}, journal {before.get('last_seq')}; "
                  f"replacement pod loaded from its PVC: counter {counter}, journal {entries}",
                  entries, "entries")


def t23_plc_app_failure(ctx, prober, w):
    """Kill the PLC pod on the active node. keepalived's check looks at MicroShift
    and the router, not the PLC, so the VIP stays and clients wait for the pod
    to come back on the same node: an application failure the guidance's health
    check does not cover."""
    n0 = ctx.names[ctx.node0]
    wait_until(lambda: w.served_by(n0, 3), 60, 0.5)
    old = plc_pod(ctx.node0)
    t0 = time.time()
    out(ctx.node0, f"{OC} -n opcua-plc delete pod {old} --grace-period=0 --force --wait=false")
    new = wait_new_plc_pod(ctx, ctx.node0, old)
    served = wait_until(lambda: w.served_by(n0, 3), 120, 0.5)
    gap = w.longest_gap(t0, time.time())
    holders = [ctx.names[x] for x in vip_holders(ctx)]
    ctx.timelines.setdefault("opcua-appfail", {})["opcua-data"] = w.timeline(t0 - 3, time.time())
    ctx.opcua["application failure"] = {"outage_s": gap, "vip_moved": holders != [n0]}
    return result("T23", "OPC-UA: PLC failure on the active node is not detected by keepalived",
                  "the health check script (MicroShift_keepalived_check) decides the failover", KCS, "info",
                  f"PLC pod killed on node01; VIP stayed on {', '.join(holders) or 'none'}; clients without data for "
                  f"{gap}s until the replacement pod ({'up' if new else 'not up'}) served again "
                  f"(served again: {served}). A check that also probes the application would fail over instead.",
                  gap, "s", extra={"opcua": ctx.opcua["application failure"]})


# ---------------------------------------------------------- split brain

def split_cmd(peer_ips, seconds):
    """Timed full cut of all traffic with the peer, on one node: host INPUT/OUTPUT
    (VRRP, SSH, everything) plus raw PREROUTING both ways (pod traffic to and from
    the peer's NodePorts), on each of the peer's addresses (management and
    replication network)."""
    rules = []
    for ip in peer_ips:
        rules += [f"INPUT -s {ip} -j DROP", f"OUTPUT -d {ip} -j DROP",
                  f"PREROUTING -t raw -s {ip} -j DROP", f"PREROUTING -t raw -d {ip} -j DROP"]
    def ipt(op, r):
        chain, rest = r.split(" ", 1)
        table = "-t raw " if "-t raw" in rest else ""
        return f"iptables {table}{op} {chain} {rest.replace('-t raw ', '')}"
    add = "; ".join(ipt("-I", r) for r in rules)
    dele = "; ".join(ipt("-D", r) for r in rules)
    return f"systemd-run --unit=ci-split-{int(time.time())} /bin/sh -c '{add}; sleep {seconds}; {dele}'"


def splitbrain_tests(ctx, prober):
    """T24: network split between the nodes. Each plant segment keeps its own
    client (segment A talks to node01, segment B to node02, both directly) plus
    the usual client on the VIP. Islands mode must keep both segments served and
    merge every write on heal; single-writer converges on node01's history and
    reports what it discards."""
    if opcua_client is None:
        return [result("T24", "Split brain", "", "-", "skip", "asyncua not installed on the runner")]
    seconds = int(env("SPLIT_SECONDS", "30"))
    ensure_baseline(ctx, prober)
    if not (wait_plc_roles(ctx, ctx.node0, 60) and wait_store_roles(ctx, ctx.node0, 60)):
        raise RuntimeError("roles not settled before the split: " + "; ".join(plc_lines(ctx)))
    ip0, ip1 = ctx.node_ip[ctx.node0], ctx.node_ip[ctx.node1]
    n0, n1 = ctx.names[ctx.node0], ctx.names[ctx.node1]
    vipc = opcua_client.Watcher(ctx.vip, first_value=300000).start()
    seg_a = opcua_client.Watcher(ip0, first_value=100000).start()
    seg_b = opcua_client.Watcher(ip1, first_value=200000).start()
    st_vip, st_a, st_b = (store_client.Writer(x, rate=5, retry_s=5).start() for x in (ctx.vip, ip0, ip1))
    writers = (vipc, seg_a, seg_b)
    stores = (st_vip, st_a, st_b)
    ctx.event_hook = lambda t0: (plc_lines(ctx) + store_stats_lines(ctx), seg_b.transitions(t0, t0 - 3))
    m = {"mode": ctx.mode, "split_s": seconds}
    try:
        time.sleep(5)
        t_node_split = node_now(ctx.node0)
        t_split = time.time()
        with concurrent.futures.ThreadPoolExecutor(2) as ex:  # both nodes at the same moment
            list(ex.map(lambda hp: out(hp[0], split_cmd(peer_ips(ctx, hp[1]), seconds)),
                        ((ctx.node0, ctx.node1), (ctx.node1, ctx.node0))))
        time.sleep(seconds / 2)
        p0, p1 = plc_status(ctx, ctx.node0) or {}, plc_status(ctx, ctx.node1) or {}
        s0, s1 = store_client.stats(ip0) or {}, store_client.stats(ip1) or {}
        holders = [ctx.names[x] for x in vip_holders(ctx)]
        m["both_active_plc"] = p0.get("role") == "ACTIVE" and p1.get("role") == "ACTIVE"
        m["both_active_store"] = s0.get("role") == "ACTIVE" and s1.get("role") == "ACTIVE"
        m["vip_holders_during_split"] = holders
        time.sleep(max(0.0, t_split + seconds - time.time()))
        t_heal = time.time()
        b_first = seg_b.first_ack(t_split)
        m["segment_b_serving_after_s"] = round(b_first - t_split, 2) if b_first else None
        m["segment_a_writes"] = len(seg_a.acked_ids(t_split, t_heal))
        m["segment_b_writes"] = len(seg_b.acked_ids(t_split, t_heal))
        # After the heal node02 is a standby again; stop the writers so the
        # comparison sees no in-flight writes.
        single = wait_until(lambda: wait_plc_roles(ctx, ctx.node0, 1), 60, 0.5)
        m["single_active_after_s"] = round(time.time() - t_heal, 2) if single else None
        for x in writers:
            x.pause_writes(0)
        for x in stores:
            x.pause()

        def converged():
            a, b = plc_status(ctx, ctx.node0) or {}, plc_status(ctx, ctx.node1) or {}
            sa, sb = store_client.stats(ip0) or {}, store_client.stats(ip1) or {}
            return (a.get("last_seq") == b.get("last_seq") and a.get("setpoint") == b.get("setpoint")
                    and a.get("vv") == b.get("vv") and sa.get("ids_sha256") == sb.get("ids_sha256"))
        conv = wait_until(converged, 60, 0.2)
        m["reconverged_after_s"] = round(time.time() - t_heal, 2) if conv else None
        acked = set().union(*(x.acked_ids() for x in writers))
        v = opcua_client.verify_writes(acked, opcua_hosts(ctx))
        p0, p1 = plc_status(ctx, ctx.node0) or {}, plc_status(ctx, ctx.node1) or {}
        sacked = set().union(*(x.acked_ids() for x in stores))
        sv = store_client.verify(sacked, store_hosts(ctx))
        # node01 holds the VIP after the heal, so its history must win: none of
        # segment A's writes (sent to node01 directly) may be lost. Identical
        # logs alone don't show it (FAILURES.md #25).
        node01_lost = (opcua_client.verify_writes(seg_a.acked_ids(), opcua_hosts(ctx))["writes_lost"]
                       + store_client.verify(st_a.acked_ids(), store_hosts(ctx))["lost_acked"])
        s1 = store_client.stats(ip1) or {}
        m.update(node01_writes_lost=node01_lost, plc_acked=len(acked), plc_writes_lost=v["writes_lost"], plc_identical=v["identical"],
                 plc_discarded=(p0.get("discarded") or 0) + (p1.get("discarded") or 0),
                 setpoint_equal=p0.get("setpoint") == p1.get("setpoint"),
                 setpoint_conflicts=p0.get("setpoint_conflicts"),
                 counter_node02_increments=(p0.get("counts") or {}).get(n1),
                 store_acked=len(sacked), store_lost=sv["lost_acked"], store_identical=sv["identical"],
                 store_discarded=(s1.get("discarded") or 0) + ((store_client.stats(ip0) or {}).get("discarded") or 0))
        ctx.splitbrain = m
        record_event(ctx, prober, "split-brain", t_split, t_node_split)  # journals cover split and heal
        ctx.timelines.setdefault("split-brain", {})["opcua-segment-b"] = seg_b.timeline(t_split - 3, time.time())
        ctx.timelines["split-brain"]["opcua-segment-a"] = seg_a.timeline(t_split - 3, time.time())
    finally:
        for x in writers + stores:
            x.stop()
        for x in writers:
            ctx.latency["plc_write"] += x.write_ms
        for x in stores:
            ctx.latency["store_write"] += x.latencies()
        ctx.event_hook = None
    contention = (f"VIP held by {', '.join(m['vip_holders_during_split']) or 'none'} during the split "
                  "(both nodes claim it on a flat lab network; in a plant each segment only sees its own node)")
    common = (f"segment A {m['segment_a_writes']} and segment B {m['segment_b_writes']} acked setpoint writes during "
              f"the split (B served {m['segment_b_serving_after_s']}s after the cut); PLC both ACTIVE: "
              f"{m['both_active_plc']}; single ACTIVE {m['single_active_after_s']}s after the heal; reconverged "
              f"{m['reconverged_after_s']}s after the heal; {contention}")
    claim = ("The guidance does not cover a split between the nodes: the application must merge or discard the "
             "writes taken on both sides")
    if ctx.mode == "islands":
        ok = (m["both_active_plc"] and m["segment_b_writes"] > 0 and m["plc_writes_lost"] == 0 and m["plc_identical"]
              and m["setpoint_equal"] and (m["setpoint_conflicts"] or 0) >= 1 and m["store_lost"] == 0
              and m["store_identical"] and m["single_active_after_s"] is not None
              and m["reconverged_after_s"] is not None)
        details = (f"islands: PLC {m['plc_acked']} acked writes, lost {m['plc_writes_lost']}, journals identical "
                   f"{m['plc_identical']}, setpoint equal {m['setpoint_equal']} ({m['setpoint_conflicts']} conflicts "
                   f"logged, last write wins), node02 production counted {m['counter_node02_increments']} increments; "
                   f"store {m['store_acked']} acked, lost {m['store_lost']}, identical {m['store_identical']}; "
                   + common)
        status = "pass" if ok else "fail"
    else:
        converged_ok = (m["plc_identical"] and m["store_identical"] and m["single_active_after_s"] is not None
                        and m["node01_writes_lost"] == 0)
        accounted = m["plc_writes_lost"] <= m["plc_discarded"] and m["store_lost"] <= m["store_discarded"]
        details = (f"single-writer: converged on node01's history {converged_ok} (node01 writes lost "
                   f"{m['node01_writes_lost']}); discarded writes: PLC "
                   f"{m['plc_discarded']} ({m['plc_writes_lost']} acked writes lost), store {m['store_discarded']} "
                   f"({m['store_lost']} lost); every loss reported: {accounted}; " + common)
        status = "fail" if not (converged_ok and accounted) else ("warn" if m["plc_writes_lost"] or m["store_lost"]
                                                                   else "pass")
    return result("T24", f"Split brain for {seconds}s, both islands serve, heal ({ctx.mode})", claim, KCS, status,
                  details, m["reconverged_after_s"], "s", extra={"splitbrain": m})


# ------------------------------------------------- client-side failover (T26)
# Alongside the VIP: one OPC-UA client per island (a small VM, lab/kvm/lab.yml
# -t clients) knows both nodes' island addresses and switches on its own (OPC UA
# non-transparent redundancy, tools/opcua_client.py DualWatcher). Faults are
# real link cuts on the client and replication paths (virsh domif-setlink on
# the runner host). Node loss cuts those links of node 01 and isolates its
# VRRP and VIP NIC as T20 does; management stays up. A frozen VM (virsh
# suspend) comes back with a stale clock, and stepping it restarts MicroShift
# (FAILURES.md #38). Metrics come from each client's own clock.

DIRECT_GAP_LIMIT_S = float(env("DIRECT_GAP_LIMIT_S", "1.0"))
DIRECT_CLAIM = ("Not in the guidance: island clients that know both nodes switch to the survivor themselves "
                "(OPC UA non-transparent redundancy), alongside the keepalived VIP")
DIRECT_TITLES = {"T26a": "Direct clients: node 01 loss, island A switches to node 02",
                 "T26b": "Direct clients: node 01 back, island A returns home",
                 "T26c": "Direct clients: replication link cut, both stay on one writer",
                 "T26d": "Direct clients: island split, each island keeps writing, merge on heal"}
CLIENT_DIR = "/opt/opcua-client"


def virsh(*args):
    r = subprocess.run(["virsh", "-c", env("LIBVIRT_URI", "qemu:///system"), *args],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"virsh {args[0]} failed: {r.stderr.strip()}")
    return r.stdout


def vm_name(ctx, h):
    return env("NODE0_VM" if h == ctx.node0 else "NODE1_VM") or h.split(".")[0]


def vm_mac(vm, net):
    for line in virsh("domiflist", vm).splitlines()[2:]:
        f = line.split()
        if len(f) >= 5 and f[2] == net:
            return f[4]
    raise RuntimeError(f"{vm} has no NIC on network {net}")


def set_links(cuts, state):
    """cuts: (vm, libvirt network name or the NIC's MAC)."""
    for vm, nic in cuts:
        virsh("domif-setlink", vm, nic if ":" in nic else vm_mac(vm, nic), state)


class RemoteDual:
    """A DualWatcher running on an island's client VM, driven over SSH."""

    def __init__(self, host, endpoints, home, first_value, tag):
        self.host, self.endpoints, self.home, self.first, self.tag = host, endpoints, home, first_value, tag
        self.dir = f"/var/tmp/ci-dual-{tag}"
        self.data = None

    def start(self):
        r = subprocess.run(["scp", *SSH_CONFIG, "-q", "-o", "BatchMode=yes", str(REPO / "tools/opcua_client.py"),
                            f"root@{self.host}:{CLIENT_DIR}/opcua_client.py"], capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise RuntimeError(f"client {self.tag}: copy failed: {r.stderr.strip()}")
        eps = ",".join(f"{k}={v}" for k, v in self.endpoints.items())
        out(self.host, f"rm -rf {self.dir}; systemd-run --unit=ci-dual-{self.tag}-{int(time.time())} --collect "
                       f"{CLIENT_DIR}/bin/python {CLIENT_DIR}/opcua_client.py dual --endpoints {eps} "
                       f"--home {self.home} --first-value {self.first} --state-dir {self.dir}")
        return self

    def status(self):
        rc, so, _ = ssh(self.host, f"cat {self.dir}/status.json 2>/dev/null", 15)
        try:
            return json.loads(so) if rc == 0 and so else {}
        except ValueError:
            return {}

    def offset(self):
        """Client clock minus runner clock, from a round trip (error < half the RTT)."""
        t0 = time.time()
        ct = float(out(self.host, "date +%s.%N"))
        return ct - (t0 + time.time()) / 2

    def pause(self):
        out(self.host, f"touch {self.dir}/pause")

    def resume(self):
        out(self.host, f"rm -f {self.dir}/pause")

    def stop(self):
        ssh(self.host, f"touch {self.dir}/stop", 15)
        if wait_until(lambda: ssh(self.host, f"test -s {self.dir}/data.json", 15)[0] == 0, 30, 0.5):
            self.data = json.loads(out(self.host, f"cat {self.dir}/data.json"))
        return self.data


def plc_in_step(a, b):
    """Both PLCs hold the same journal and setpoint. Islands mode compares
    version vectors; single-writer has none (its status has no "vv"), so it
    compares journal lengths, as T24 does (FAILURES.md #41)."""
    if not (a and b) or a.get("setpoint") != b.get("setpoint"):
        return False
    if "vv" in a or "vv" in b:
        return a.get("vv") == b.get("vv")
    return a.get("last_seq") is not None and a.get("last_seq") == b.get("last_seq")


def direct_tests(ctx, prober):
    ids = list(DIRECT_TITLES)
    hosts = {"A": env("CLIENT_A_HOST"), "B": env("CLIENT_B_HOST")}
    missing = [v for v in ("CLIENT_A_HOST", "CLIENT_B_HOST", "REPL_IF", "ISLAND_A_IF", "ISLAND_B_IF") if not env(v)]
    no_ip = [f"{n}/{ctx.names[h]}" for n in ("repl", "isla", "islb") for h in (ctx.node0, ctx.node1)
             if h not in ctx.net_ip[n]]
    if opcua_client is None or missing or no_ip:
        why = ("asyncua not installed on the runner" if opcua_client is None else
               f"needs the island clients and lab networks (lab/kvm/lab.yml -t up,clients): unset {', '.join(missing)}"
               if missing else f"no address on {', '.join(no_ip)} (role lab_nets)")
        return [result(i, DIRECT_TITLES[i], DIRECT_CLAIM, "-", "skip", why) for i in ids]
    loss_s, cut_s = int(env("DIRECT_LOSS_S", "20")), int(env("DIRECT_CUT_S", "30"))
    net = env("LAB_NET", "ushift")
    vm0, vm1 = vm_name(ctx, ctx.node0), vm_name(ctx, ctx.node1)
    n0, n1 = ctx.names[ctx.node0], ctx.names[ctx.node1]
    ensure_baseline(ctx, prober)
    if not wait_plc_roles(ctx, ctx.node0, 60):
        raise RuntimeError("PLC roles not settled: " + "; ".join(plc_lines(ctx)))
    port = 30484
    eps = {k: {"node01": f"{ctx.net_ip[x][ctx.node0]}:{port}", "node02": f"{ctx.net_ip[x][ctx.node1]}:{port}"}
           for k, x in (("A", "isla"), ("B", "islb"))}
    # Write ids are idempotent on the PLC, so they must be new on every run: a
    # lab that isn't torn down between runs keeps its journals, and repeated
    # ids would be no-ops (no conflicts, "0 lost" by default; FAILURES.md #38).
    # Per run: a base from the clock (10 000 ids per second, ~1 000 used); per
    # writer: the fraction. Exact in a double (< 2^53).
    base = (int(time.time()) % 10**7) * 10_000
    cl = {"A": RemoteDual(hosts["A"], eps["A"], "node01", base + 0.001, "a"),
          "B": RemoteDual(hosts["B"], eps["B"], "node02", base + 0.002, "b")}
    vipw = opcua_client.Watcher(ctx.vip, first_value=base + 0.003).start()
    win, conf, vip_m = {}, {}, {}
    all_cuts = [(vm, f"{net}-{x}") for vm in (vm0, vm1) for x in ("repl", "isla", "islb")]
    # Node 01 lost to everyone. Its island and replication links are cut on the
    # host; VRRP is cut as in T20 (isolate_cmd: VRRP dropped before the VIP NIC
    # goes down, timed, self-restoring), or keepalived's FAULT advert reaches
    # node 02 over the management NIC and the takeover is a planned one.
    # Management stays up for the runner.
    loss_cuts = [(vm0, f"{net}-{x}") for x in ("repl", "isla", "islb")]

    def conflicts():
        # Per node: which side logs a concurrent write depends on which merges
        # the other's entries first, so a phase's count is the larger delta.
        return [(plc_status(ctx, h) or {}).get("setpoint_conflicts") or 0 for h in (ctx.node0, ctx.node1)]

    def conflict_delta(k0, k1):
        if k0 not in conf or k1 not in conf:
            return 0
        return max(b - a for a, b in zip(conf[k0], conf[k1]))

    pauses = []  # (paused, resumed), runner clock: writes stop on purpose, not a gap

    def converge():
        t_pause = time.time()
        for c in cl.values():
            c.pause()
        time.sleep(1.0)  # let in-flight writes land before comparing the journals
        ok = wait_until(lambda: plc_in_step(plc_status(ctx, ctx.node0), plc_status(ctx, ctx.node1)), 90, 0.5)
        for c in cl.values():
            c.resume()
        pauses.append((t_pause, time.time()))
        return ok

    def ack_after(k, node, t):
        s = cl[k].status()
        return s.get("last_target") == node and (s.get("last_ack") or 0) - off[k] > t

    try:
        for c in cl.values():
            c.start()
        for k, c in cl.items():
            if not wait_until(lambda c=c: (lambda s: bool(s.get("up")) and all(s["up"].values())
                                           and s.get("acks", 0) > 0)(c.status()), 90, 0.5):
                raise RuntimeError(f"client {k}: no sessions on both nodes: {c.status()}")
        off = {k: c.offset() for k, c in cl.items()}
        wait_until(lambda: vipw.served_by(n0, 3), 60, 0.5)

        # T26a: node 01 lost (all links but management cut), then back (T26b)
        t_loss = time.time()
        out(ctx.node0, isolate_cmd(ctx.vip_iface, peer_ips(ctx, ctx.node1), loss_s, link_down=True))
        set_links(loss_cuts, "down")
        try:
            win["switched"] = wait_until(lambda: ack_after("A", "node02", t_loss), 30, 0.3)
            time.sleep(max(0.0, t_loss + loss_s - time.time()))
        finally:
            set_links(loss_cuts, "up")
        t_resume = time.time()
        win["T26a"] = (t_loss, t_resume)
        win["home"] = wait_until(lambda: ack_after("A", "node01", t_resume), 180, 0.5)
        t_home = time.time()
        win["T26b"] = (t_resume, t_home + 2)
        vip_m = vipw.metrics(t_loss, n0, n1)
        time.sleep(2)
        win["converged_b"] = converge()

        # T26c: replication link cut, clients still see both nodes
        ensure_baseline(ctx, prober)
        wait_plc_roles(ctx, ctx.node0, 60)
        conf["c0"] = conflicts()
        t_c0 = time.time()
        cuts = [(vm0, f"{net}-repl"), (vm1, f"{net}-repl")]
        set_links(cuts, "down")
        try:
            time.sleep(cut_s)
        finally:
            set_links(cuts, "up")
        win["T26c"] = (t_c0, time.time())
        win["converged_c"] = converge()
        conf["c1"] = conflicts()

        # T26d: island split: replication and both cross links cut
        conf["d0"] = conflicts()
        t_d0 = time.time()
        cuts = [(vm0, f"{net}-repl"), (vm1, f"{net}-repl"), (vm0, f"{net}-islb"), (vm1, f"{net}-isla")]
        set_links(cuts, "down")
        try:
            time.sleep(cut_s)
        finally:
            set_links(cuts, "up")
        t_d1 = time.time()
        win["T26d"] = (t_d0, t_d1)
        win["converged_d"] = converge()
        win["heal_s"] = round(time.time() - t_d1, 2)
        conf["d1"] = conflicts()
    finally:
        for step in (lambda: set_links(loss_cuts, "up"), lambda: set_links(all_cuts, "up")):
            try:
                step()
            except Exception:
                pass
        for c in cl.values():
            try:
                c.stop()
            except Exception:
                pass
        vipw.stop()
        ctx.latency["plc_write"] += vipw.write_ms

    data = {k: c.data for k, c in cl.items()}
    if not all(data.values()):
        raise RuntimeError("could not collect the island clients' data")
    pad = 1.0
    node01_ids = {e["id"] for e in opcua_client.journal(opcua_hosts(ctx)["node01"])[0]}

    def phase(k, name):
        a, b = win[name]
        # Pad the window, but not into the runner's own write pauses (converge).
        a = max([a - pad] + [r for _, r in pauses if r <= a])
        b = min([b + pad] + [p for p, _ in pauses if p >= b])
        d = data[k]
        mm = opcua_client.dual_metrics(d, a + off[k], b + off[k])
        acked = {i for i, x in d["acked"].items() if a + off[k] <= x[0] <= b + off[k]}
        mm["lost"] = len(acked - node01_ids)
        return mm

    m = {"mode": ctx.mode, "loss_s": loss_s, "cut_s": cut_s, "vip": vip_m,
         **{f"{ph}_{k}": phase(k, ph) for ph in ("T26a", "T26b", "T26c", "T26d") for k in ("A", "B")},
         "lost_total": {k: len(set(data[k]["acked"]) - node01_ids) for k in data},
         "conflicts_c": conflict_delta("c0", "c1"), "conflicts_d": conflict_delta("d0", "d1"),
         **{k: win.get(k) for k in ("switched", "home", "converged_b", "converged_c", "converged_d", "heal_s")}}
    ctx.direct = m
    isl = ctx.mode == "islands"

    def st(ok):
        return ("pass" if ok else "fail") if isl else "info"

    a, b_ = m["T26a_A"], m["T26b_A"]
    res = [result("T26a", DIRECT_TITLES["T26a"], DIRECT_CLAIM, "-",
                  st(m["switched"] and a["write_gap_s"] <= DIRECT_GAP_LIMIT_S and a["acked_by"].get("node02", 0) > 0
                     and a["lost"] == 0 and m["T26a_B"]["lost"] == 0),
                  f"{ctx.mode}: node 01 cut off {loss_s}s; island A longest write gap {a['write_gap_s']}s "
                  f"(read gap {a['read_gap_s']}s), {a['acked_by'].get('node02', 0)} writes on node 02, "
                  f"{a['write_fails']} failed attempts, lost {a['lost']}; island B write gap "
                  f"{m['T26a_B']['write_gap_s']}s. Same event through the VIP: RTO {vip_m.get('rto_s')}s, outage "
                  f"{vip_m.get('outage_s')}s", a["write_gap_s"], "s", DIRECT_GAP_LIMIT_S, extra={"direct": m}),
           result("T26b", DIRECT_TITLES["T26b"], DIRECT_CLAIM, "-",
                  st(m["home"] and b_["write_fails"] == 0 and b_["lost"] == 0 and m["converged_b"]),
                  f"{ctx.mode}: island A back on node 01: {m['home']}; write gap {b_['write_gap_s']}s, "
                  f"{b_['write_fails']} failed attempts, lost {b_['lost']}; journals converged {m['converged_b']}",
                  b_["write_gap_s"], "s")]
    c_a, c_b = m["T26c_A"], m["T26c_B"]
    one_writer = set(c_a["acked_by"]) <= {"node01"} and set(c_b["acked_by"]) <= {"node01"}
    res.append(result("T26c", DIRECT_TITLES["T26c"], DIRECT_CLAIM, "-",
                      st(one_writer and m["conflicts_c"] == 0 and c_a["lost"] + c_b["lost"] == 0 and m["converged_c"]),
                      f"{ctx.mode}: replication cut {cut_s}s; writes by node: A {c_a['acked_by']}, B {c_b['acked_by']}; "
                      f"setpoint conflicts {m['conflicts_c']}; lost A {c_a['lost']}, B {c_b['lost']}; "
                      f"converged {m['converged_c']}", m["conflicts_c"], "conflicts"))
    d_a, d_b = m["T26d_A"], m["T26d_B"]
    res.append(result("T26d", DIRECT_TITLES["T26d"], DIRECT_CLAIM, "-",
                      st(d_b["write_gap_s"] <= DIRECT_GAP_LIMIT_S and d_b["acked_by"].get("node02", 0) > 0
                         and d_a["lost"] + d_b["lost"] == 0 and m["converged_d"] and m["conflicts_d"] >= 1),
                      f"{ctx.mode}: island split {cut_s}s; island B write gap {d_b['write_gap_s']}s, "
                      f"{d_b['acked_by'].get('node02', 0)} writes on node 02, A {d_a['acked_by'].get('node01', 0)} on "
                      f"node 01; lost A {d_a['lost']}, B {d_b['lost']}; setpoint conflicts {m['conflicts_d']} "
                      f"(last write wins); converged {m['converged_d']} {m['heal_s']}s after the heal",
                      d_b["write_gap_s"], "s", DIRECT_GAP_LIMIT_S))
    return res


# ------------------------------------------------------ PRP LAN cuts (T27)
# prp0 (role prp) is a kernel hsr device in PRP mode (IEC 62439-3) over two
# NICs on independent LANs: each frame goes out on both, the receiver keeps the
# first copy. VRRP and replication stay on the article's paths; prp0 carries
# its own traffic: a shadow keepalived instance (VI_PRP, same timers as the VIP
# instances, no health check) and a 100/s ping stream from node01 to node02.
# Cutting one LAN (virsh domif-setlink on both nodes) must cost neither a
# VRRP transition nor a packet; cutting both must make the shadow instance
# react. domif-setlink drops carrier on the node's own ports, so with both
# down prp0 itself goes down and keepalived puts VI_PRP into FAULT on both
# nodes (an outage, not MASTER/MASTER). A split needs carrier to stay up,
# e.g. a switch failing further away, which this cut can't produce.
# Zero loss alone doesn't prove a cut happened, so the cut port's receive
# counter must stop while the other one keeps counting.

PRP_CLAIM = ("Not in the guidance: over a PRP pair (IEC 62439-3), VRRP survives the loss of one LAN with no "
             "transition and no lost packet, so that loss can't cause a split brain")
PRP_TITLES = {"T27a": "PRP: LAN A cut, no VRRP change, no packet lost",
              "T27b": "PRP: LAN B cut, no VRRP change, no packet lost",
              "T27c": "PRP: both LANs cut, VRRP reacts (control)"}
PRP_PING_INTERVAL_S = 0.01


def rx_packets(h, ports):
    so = out(h, "; ".join(f"cat /sys/class/net/{p}/statistics/rx_packets" for p in ports))
    return dict(zip(ports, (int(x) for x in so.split())))


PING_RE = re.compile(r"(\d+) packets transmitted, (\d+) received(?:, \+(\d+) duplicates)?")


def ping_counts(text):
    """(sent, received, duplicates) from ping's summary line, or None."""
    m = PING_RE.search(text)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)) if m else None


def prp_states(journals, t_from, t_to):
    """Shadow-instance state changes per node within [t_from, t_to] (node clock)."""
    return {n: [st for t, st in keepalived_states([(t, m) for t, m in j if PRP_INSTANCE in m]) if t_from <= t <= t_to]
            for n, j in journals.items()}


def prp_vip(ctx):
    """The shadow instance's VIP: .10 in prp0's /24 (keepalived.conf.j2)."""
    return ctx.net_ip["prp"][ctx.node0].rsplit(".", 1)[0] + ".10"


def prp_master_is_node01(ctx):
    held = [ssh(h, f"ip -4 -o addr show dev prp0 | grep -qw '{prp_vip(ctx)}'")[0] == 0 for h in (ctx.node0, ctx.node1)]
    return held == [True, False]


def prp_outcome(s0, s1):
    """What a double-LAN cut did to the shadow instance, from each node's states."""
    if "MASTER" in s1 and "FAULT" not in s0:
        return "split (both MASTER)"
    if "FAULT" in s0 and "FAULT" in s1:
        return "FAULT on both (prp0 down, no MASTER: an outage, not a split)"
    return "mixed" if (s0 or s1) else "no reaction"


def prp_cut(ctx, name, lans, seconds):
    """Cut `lans` (prpa/prpb) on both nodes for `seconds` while node01 pings
    node02 over prp0; return what the shadow instance and the stream saw."""
    net = env("LAB_NET", "ushift")
    vms = (vm_name(ctx, ctx.node0), vm_name(ctx, ctx.node1))
    ports = {"prpa": env("PRP_IF_A"), "prpb": env("PRP_IF_B")}
    peer = ctx.net_ip["prp"][ctx.node1]
    cuts = [(vm, f"{net}-{x}") for vm in vms for x in lans]
    count = int((seconds + 4) / PRP_PING_INTERVAL_S)
    ping = {}

    def run_ping():
        # -W 1: a reply later than 1 s counts as lost; the stream starts 1 s
        # before the cut and ends ~3 s after it.
        ping["out"] = ssh(ctx.node0, f"ping -q -n -i {PRP_PING_INTERVAL_S} -W 1 -c {count} {peer}",
                          timeout=seconds + 60)[1]

    if not wait_until(lambda: prp_master_is_node01(ctx), 60, 1):
        raise RuntimeError(f"{name}: shadow VRRP instance not MASTER on node01 only before the cut")
    t_node = node_now(ctx.node0)
    pinger = threading.Thread(target=run_ping, daemon=True)
    pinger.start()
    time.sleep(1.0)  # stream running before the cut
    t0 = time.time()
    set_links(cuts, "down")
    rx0 = rx1 = None
    try:
        if wait_until(lambda: time.time() > t0 + 1, 5, 0.1):  # clear of the cut's edge
            rx0 = rx_packets(ctx.node0, list(ports.values()))
        time.sleep(max(0.0, t0 + seconds - 1 - time.time()))
        rx1 = rx_packets(ctx.node0, list(ports.values()))
        time.sleep(max(0.0, t0 + seconds - time.time()))
    finally:
        set_links(cuts, "up")
    t1 = time.time()
    pinger.join(seconds + 70)
    counts = ping_counts(ping.get("out", ""))
    # After the heal node01 keeps or takes back the shadow VIP (preempt).
    rejoined = wait_until(lambda: prp_master_is_node01(ctx), 30, 0.5)
    journals = {ctx.names[h]: journal(h, t_node - 2, include_prp=True) for h in (ctx.node0, ctx.node1)}
    for i, (n, j) in enumerate(journals.items(), 1):
        save(ctx, f"journal-{name}-node{i:02d}.log", "\n".join(f"{t:.3f} {m}" for t, m in j))
    ctx.events.append({"name": name, "t": t0})
    return {"lans_cut": list(lans), "cut_s": seconds,
            "rx_during_cut": {x: (rx1[p] - rx0[p]) if rx0 and rx1 else None for x, p in ports.items()},
            "vrrp_changes": prp_states(journals, t_node, t_node + (t1 - t0) + 5),
            "ping_sent": counts[0] if counts else None, "ping_lost": counts[0] - counts[1] if counts else None,
            "ping_duplicates": counts[2] if counts else None, "shadow_vip_back": rejoined}


def prp_tests(ctx, prober):
    ids = list(PRP_TITLES)
    missing = [v for v in ("PRP_IF_A", "PRP_IF_B") if not env(v)]
    if not prp_on(ctx) or missing:
        why = ("prp0 not deployed (lab/kvm/lab.yml -t up, role prp; PRP_ENABLED=false turns it off)"
               if not prp_on(ctx) else f"unset {', '.join(missing)}")
        return [result(i, PRP_TITLES[i], PRP_CLAIM, "-", "skip", why) for i in ids]
    seconds = int(env("PRP_CUT_S", "20"))
    m = {"T27a": prp_cut(ctx, "prp-lan-a", ("prpa",), seconds),
         "T27b": prp_cut(ctx, "prp-lan-b", ("prpb",), seconds),
         "T27c": prp_cut(ctx, "prp-both", ("prpa", "prpb"), seconds)}
    ctx.prp = m
    res = []
    for tid, cut, other in (("T27a", "prpa", "prpb"), ("T27b", "prpb", "prpa")):
        x = m[tid]
        rx = x["rx_during_cut"]
        proven = rx[cut] == 0 and (rx[other] or 0) > 0
        quiet = not any(x["vrrp_changes"].values())
        ok = proven and quiet and x["ping_lost"] == 0 and x["ping_duplicates"] == 0
        res.append(result(tid, PRP_TITLES[tid], PRP_CLAIM, "-", "pass" if ok else "fail",
                          f"{x['cut_s']}s cut; frames received on node01 during the cut: {cut} {rx[cut]}, "
                          f"{other} {rx[other]} (cut proven: {proven}); shadow VRRP transitions {x['vrrp_changes']}; "
                          f"ping over prp0: {x['ping_sent']} sent, {x['ping_lost']} lost, "
                          f"{x['ping_duplicates']} duplicates", x["ping_lost"], "packets", 0, extra={"prp": x}))
    x = m["T27c"]
    # A control: the cut must really take VRRP away, or T27a/b's silence means nothing.
    reacted = all(x["vrrp_changes"].get(ctx.names[h]) for h in (ctx.node0, ctx.node1))
    x["outcome"] = prp_outcome(x["vrrp_changes"].get(ctx.names[ctx.node0], []),
                               x["vrrp_changes"].get(ctx.names[ctx.node1], []))
    res.append(result("T27c", PRP_TITLES["T27c"], PRP_CLAIM, "-",
                      "pass" if reacted and x["shadow_vip_back"] else "fail",
                      f"both LANs cut {x['cut_s']}s; shadow VRRP transitions {x['vrrp_changes']}: {x['outcome']}; "
                      f"node01 master again after the heal: {x['shadow_vip_back']}; ping {x['ping_sent']} sent, "
                      f"{x['ping_lost']} lost. PRP removes the single-LAN failure, not the double one",
                      x["ping_lost"], "packets", extra={"prp": x}))
    return res


# ------------------------------------------------------------------- main

# ------------------------------------------------------ edge collapse (T25)
# Layered defense (user-docs/HLD.md): a runaway pod (DotNetBuggyApp) leaks
# memory, burns CPU and fills its ephemeral storage on node01 while the API
# server, the PLC and keepalived are watched. Not a KCS 7127121 claim.

BUGGY_NS = "dotnet-buggy-app"
BUGGY_PORT = 30881
EDGE_CLAIM = "beyond KCS 7127121: a runaway pod stays inside its namespace fence"


def pod_restarts(pod):
    """Sum of container restart counts of one pod (from `oc get pod -o json`)."""
    return sum(c.get("restartCount", 0) for c in pod.get("status", {}).get("containerStatuses", []))


def last_termination_reason(pod):
    """Reason of the last container termination (e.g. OOMKilled), or None."""
    for c in pod.get("status", {}).get("containerStatuses", []):
        term = (c.get("lastState") or {}).get("terminated")
        if term:
            return term.get("reason")
    return None


def is_evicted(pod):
    st = pod.get("status", {})
    return st.get("phase") == "Failed" and st.get("reason") == "Evicted"


def eviction_messages(events, since):
    """Kubelet 'Evicted' messages from `oc get events -o json` at or after
    epoch `since`. On Kubernetes 1.35 an evicted pod whose process exits 0 on
    SIGTERM ends as phase Succeeded with no reason: the Event is the only
    record of the eviction (FAILURES.md #32)."""
    out = []
    for e in events.get("items", []):
        if e.get("reason") != "Evicted" or e.get("involvedObject", {}).get("kind") != "Pod":
            continue
        ts = e.get("lastTimestamp") or e.get("eventTime") or (e.get("metadata") or {}).get("creationTimestamp")
        try:
            t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except (AttributeError, ValueError):
            continue
        if t >= since - 1:
            out.append(e.get("message", ""))
    return out


def availability(samples):
    """(fraction of OK samples, longest outage in s) for one target's samples.
    An outage runs from its first failed sample to the next OK sample (or the
    last sample when it never recovered)."""
    samples = sorted(samples, key=lambda s: s.t)
    if not samples:
        return 0.0, None
    ok = sum(s.ok for s in samples)
    gap, start = 0.0, None
    for s in samples:
        if not s.ok and start is None:
            start = s.t
        elif s.ok and start is not None:
            gap, start = max(gap, s.t - start), None
    if start is not None:
        gap = max(gap, samples[-1].t - start)
    return round(ok / len(samples), 4), round(gap, 2)


KEEPALIVED_STATE_RE = re.compile(r"Entering (MASTER|BACKUP|FAULT) STATE")


def keepalived_states(lines):
    """VRRP state entries in journal lines [(t, msg)] -> [(t, state)]."""
    return [(t, m.group(1)) for t, msg in lines if (m := KEEPALIVED_STATE_RE.search(msg))]


class SshApiPoller:
    """Fallback for API readiness when the runner can't reach :6443: runs
    `oc get --raw /readyz` over SSH, once a second per node."""

    def __init__(self, hosts, names, interval=1.0):
        self.hosts, self.names, self.interval = hosts, names, interval
        self.samples, self._stop = [], threading.Event()
        self._lock = threading.Lock()
        self._threads = [threading.Thread(target=self._run, args=(h,), daemon=True) for h in hosts]

    def _run(self, h):
        name = f"api-{self.names[h]}"
        while not self._stop.is_set():
            t = time.time()
            try:
                rc, so, se = ssh(h, f"timeout 5 {OC} get --raw /readyz", timeout=15)
                ok, err = rc == 0 and so.startswith("ok"), "" if rc == 0 else f"rc={rc}"
            except Exception as e:
                ok, err = False, type(e).__name__
            with self._lock:
                self.samples.append(probe.Sample(t, name, ok, self.names[h] if ok else None,
                                                 (time.time() - t) * 1000, err))
            self._stop.wait(max(0.0, self.interval - (time.time() - t)))

    def start(self):
        for t in self._threads:
            t.start()
        return self

    def stop(self):
        self._stop.set()
        for t in self._threads:
            t.join(20)

    def snapshot(self, target=None, since=0.0):
        with self._lock:
            return sorted((s for s in self.samples if s.t >= since and (target is None or s.target == target)),
                          key=lambda s: s.t)


def api_watcher(ctx):
    """Poll each node's /readyz from the runner (5/s); over SSH if :6443 is closed."""
    targets = [probe.Target(f"api-{ctx.names[h]}", "https-status", ctx.node_ip[h], 6443, path="/readyz")
               for h in (ctx.node0, ctx.node1)]
    if all(probe.sample_once(t, 2.0).ok for t in targets):
        return probe.Prober(targets, 0.2, 1.0).start(), "runner -> :6443/readyz every 200 ms"
    return SshApiPoller([ctx.node0, ctx.node1], ctx.names).start(), "ssh oc get --raw /readyz every 1 s"


def buggy_pods(h):
    return json.loads(out(h, f"{OC} -n {BUGGY_NS} get pods -o json"))["items"]


def buggy_running(h):
    return [p for p in buggy_pods(h) if p["status"].get("phase") == "Running"
            and all(c.get("ready") for c in p["status"].get("containerStatuses", []))]


def fresh_buggy_pod(h):
    """Start each T25 phase from a new pod: a phase that leaves the app in a
    bad state (e.g. a full heap) must not decide the next one (FAILURES.md #31)."""
    out(h, f"{OC} -n {BUGGY_NS} delete pods --all --wait=true", timeout=180)
    if not wait_until(lambda: buggy_running(h), 180, 2):
        raise RuntimeError("dotnet-buggy-app did not come back Running/Ready on node01")


def ns_restarts(h, ns):
    return sum(pod_restarts(p) for p in json.loads(out(h, f"{OC} -n {ns} get pods -o json"))["items"])


def trigger(ctx, h, path):
    """Fire a DotNetBuggyApp endpoint. Returns the HTTP status, or None when
    the request was cut off (the leak endpoint never answers)."""
    try:
        with urllib.request.urlopen(f"http://{ctx.node_ip[h]}:{BUGGY_PORT}{path}", timeout=3) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return None


def platform_state(h):
    """MicroShift restarts, its PID and etcd's start time: any change means
    the control plane was hit."""
    return out(h, "systemctl show -p NRestarts -p MainPID --value microshift; "
                  "systemctl show -p ActiveEnterTimestampMonotonic --value microshift-etcd.scope").split()


def throttled(h):
    """nr_throttled of the buggy app's container cgroup (cgroup v2)."""
    cid = out(h, f"crictl ps -q --name '^app$' --label io.kubernetes.pod.namespace={BUGGY_NS} | head -1")
    return int(out(h, f"cat $(find /sys/fs/cgroup -type d -name 'crio-{cid}*.scope' | head -1)/cpu.stat "
                      f"| awk '$1==\"nr_throttled\" {{print $2}}'"))


def node_condition(h, cond):
    return out(h, f"{OC} get nodes -o jsonpath='{{.items[0].status.conditions[?(@.type==\"{cond}\")].status}}'")


def var_free_pct(h):
    return 100 - int(out(h, "df --output=pcent /var | tail -1").strip().rstrip("%"))


def t25_edge_collapse(ctx, prober):
    h, n0 = ctx.node0, ctx.names[ctx.node0]
    rc, _, _ = ssh(h, f"{OC} -n {BUGGY_NS} get deploy dotnet-buggy-app")
    if rc != 0:
        return [result("T25", "Edge collapse: runaway pod fenced in its namespace", EDGE_CLAIM, "-", "skip",
                       "dotnet-buggy-app not deployed (BUGGY_APP_ENABLED=false)")]
    plc_gap_limit = float(env("EDGE_PLC_GAP_S", "2"))
    api_gap_limit = float(env("EDGE_API_GAP_S", "2"))
    nodefs_min = float(env("EDGE_NODEFS_MIN_PCT", "15"))
    ensure_baseline(ctx, prober)
    wait_plc_roles(ctx, ctx.node0)
    if not wait_until(lambda: buggy_running(h), 180, 2):
        raise RuntimeError("dotnet-buggy-app not Running/Ready on node01")
    neighbours = {ns: ns_restarts(h, ns) for ns in ("opcua-plc", "replicated-store")}
    plat0 = platform_state(h)
    var0 = var_free_pct(h)
    t_node0 = node_now(h)
    api, api_how = api_watcher(ctx)
    w = opcua_client.Watcher(ctx.vip).start() if opcua_client else None
    res, phases = [], {}
    disk_pressure = []
    try:
        if w:
            wait_until(lambda: w.served_by(n0, 3), 60, 0.5)

        # T25a: memory leak -> OOMKilled inside the 384Mi limit
        fresh_buggy_pod(h)
        before = buggy_running(h)[0]
        t_a = time.time()
        trigger(ctx, h, "/triggerMemoryLeak")
        oom = wait_until(lambda: any(last_termination_reason(p) == "OOMKilled" and pod_restarts(p) > pod_restarts(before)
                                     for p in buggy_pods(h)), 90, 1)
        t_oom = round(time.time() - t_a, 1)
        record_event(ctx, prober, "edge-memory", t_a, node_now(h) - (time.time() - t_a))
        phases["memory"] = (t_a, time.time())
        hit = {ns: ns_restarts(h, ns) - n for ns, n in neighbours.items()}
        ok = oom and not any(hit.values())
        res.append(result("T25a", "Edge collapse: memory leak is OOMKilled inside its own limit",
                          EDGE_CLAIM, "-", "pass" if ok else "fail",
                          (f"OOMKilled after {t_oom}s" if oom else "no OOMKilled within 90s")
                          + f"; neighbour restarts {hit}", t_oom if oom else None, "s", 90))

        # T25b: CPU spike -> throttled at 500m, platform CPUs untouched
        fresh_buggy_pod(h)
        thr0 = throttled(h)
        t_b = time.time()
        code = trigger(ctx, h, "/triggerCpuSpike?seconds=60&threads=4")
        if code == 404:
            res.append(result("T25b", "Edge collapse: CPU spike is throttled inside its own limit", EDGE_CLAIM,
                              "-", "skip", "image has no /triggerCpuSpike (needs the upstream v2 image)"))
        else:
            # Observe for the length of the spike: the load itself is the condition.
            wait_until(lambda: time.time() - t_b > 62, 70, 1)
            thr = throttled(h) - thr0
            phases["cpu"] = (t_b, time.time())
            record_event(ctx, prober, "edge-cpu", t_b, node_now(h) - (time.time() - t_b))
            av = [availability(api.snapshot(t, t_b)) for t in (f"api-{ctx.names[x]}" for x in (ctx.node0, ctx.node1))]
            gap = w.longest_gap(t_b, time.time()) if w else 0
            ok = thr > 0 and all(g is not None and g <= api_gap_limit for _, g in av) and gap <= plc_gap_limit
            res.append(result("T25b", "Edge collapse: CPU spike is throttled inside its own limit", EDGE_CLAIM,
                              "-", "pass" if ok else "fail",
                              f"HTTP {code}; throttled periods +{thr}; API availability/longest gap {av}; "
                              f"PLC longest gap {gap}s", gap, "s", plc_gap_limit))

        # T25c: disk fill -> evicted for ephemeral storage, node never under DiskPressure
        fresh_buggy_pod(h)
        t_c = time.time()
        code = trigger(ctx, h, "/triggerDiskFill?mb=400&path=/tmp")
        if code == 404:
            res.append(result("T25c", "Edge collapse: disk fill is evicted before the node fills", EDGE_CLAIM,
                              "-", "skip", "image has no /triggerDiskFill (needs the upstream v2 image)"))
        else:
            t_c_node = node_now(h)
            ev_msgs = []

            def evicted_yet():
                disk_pressure.append(node_condition(h, "DiskPressure"))
                ev_msgs[:] = eviction_messages(json.loads(out(h, f"{OC} -n {BUGGY_NS} get events -o json")), t_c_node)
                return bool(ev_msgs) or any(is_evicted(p) for p in buggy_pods(h))
            ev = wait_until(evicted_yet, 150, 3)
            t_ev = round(time.time() - t_c, 1)
            phases["disk"] = (t_c, time.time())
            record_event(ctx, prober, "edge-disk", t_c, node_now(h) - (time.time() - t_c))
            var1 = var_free_pct(h)
            ok = ev and "True" not in disk_pressure and var1 > nodefs_min
            res.append(result("T25c", "Edge collapse: disk fill is evicted before the node fills", EDGE_CLAIM,
                              "-", "pass" if ok else "fail",
                              (f"evicted after {t_ev}s ({ev_msgs[0] if ev_msgs else 'phase Failed/Evicted'})"
                               if ev else "not evicted within 150s")
                              + f"; DiskPressure seen: {'True' in disk_pressure}; /var free {var0}% -> {var1}%",
                              t_ev if ev else None, "s", 150))
            ssh(h, f"{OC} -n {BUGGY_NS} delete pods --field-selector=status.phase!=Running")
    finally:
        t_end = time.time()
        api.stop()
        if w:
            w.stop()

    # T25d: the whole event, seen from the control plane and the VIP
    states = keepalived_states(journal(ctx.node0, t_node0) + journal(ctx.node1, t_node0))
    plat1 = platform_state(h)
    av = {t: availability(api.snapshot(t, t_a)) for t in (f"api-{ctx.names[x]}" for x in (ctx.node0, ctx.node1))}
    gap = w.longest_gap(t_a, t_end) if w else None
    vip_ok = vip_holders(ctx) == [ctx.node0] and not states
    ok = (vip_ok and plat1 == plat0 and all(g is not None and g <= api_gap_limit for _, g in av.values())
          and (gap is None or gap <= plc_gap_limit))
    ctx.timelines["edge-collapse"] = {t: probe.timeline(api.snapshot(t, t_a), t_a - 3, t_end) for t in av}
    if w:
        ctx.timelines["edge-collapse"]["opcua-data"] = w.timeline(t_a - 3, t_end)
    ctx.edge = {"api_probe": api_how, "api": {t: {"availability": a, "longest_gap_s": g} for t, (a, g) in av.items()},
                "plc_longest_gap_s": gap, "vrrp_state_changes": [s for _, s in states],
                "platform_unchanged": plat1 == plat0,
                "phases_s": {k: round(b - a, 1) for k, (a, b) in phases.items()}}
    res.append(result("T25d", "Edge collapse: control plane, PLC and VIP unaffected throughout", EDGE_CLAIM, "-",
                      "pass" if ok else "fail",
                      f"API ({api_how}) {av}; PLC longest gap {gap}s; VRRP state changes {[s for _, s in states]}; "
                      f"microshift/etcd restarted: {plat1 != plat0}",
                      max(g or 0 for _, g in av.values()), "s", api_gap_limit))
    for _ in range(3):
        if buggy_running(h):
            break
        ssh(h, f"{OC} -n {BUGGY_NS} delete pods --all --wait=false")
        wait_until(lambda: buggy_running(h), 120, 2)
    return res


def environment_info(ctx):
    h = ctx.node0
    return {
        "rhel": out(h, "cat /etc/redhat-release"),
        "microshift": out(h, "rpm -q --qf '%{VERSION}-%{RELEASE}' microshift"),
        "keepalived": out(h, "rpm -q --qf '%{VERSION}-%{RELEASE}' keepalived"),
        "gitops": ssh(h, "rpm -q --qf '%{VERSION}-%{RELEASE}' microshift-gitops")[1],
        "kernel": out(h, "uname -r"),
        # Package that ships the hsr (PRP) kernel module, when prp0 is deployed.
        "hsr_module": ssh(h, "rpm -qf --qf '%{NAME}' $(modinfo -n hsr)")[1] if prp_on(ctx) else None,
        "nodes": [ctx.names[ctx.node0], ctx.names[ctx.node1]],
    }


def client_rtt(ctx):
    samples = [probe.sample_once(probe.Target("rtt", "tcp", ctx.vip, 30400), 1.0) for _ in range(10)]
    ok = sorted(s.latency_ms for s in samples if s.ok)
    return round(ok[len(ok) // 2], 1) if ok else None


def write_junit(doc, path):
    """JUnit XML from the (already redacted) results: one suite per group."""
    suites = ET.Element("testsuites", name="1n1-microshift-ci", timestamp=doc["started"])
    by_group = {}
    for t in doc["tests"]:
        by_group.setdefault(t.get("group", "-"), []).append(t)
    for group, tests in by_group.items():
        suite = ET.SubElement(suites, "testsuite", name=group, tests=str(len(tests)),
                              failures=str(sum(t["status"] == "fail" for t in tests)),
                              skipped=str(sum(t["status"] == "skip" for t in tests)),
                              time=f"{sum(t.get('duration_s', 0) for t in tests):.2f}")
        for t in tests:
            case = ET.SubElement(suite, "testcase", classname=f"1n1.{group}", name=f"{t['id']} {t['title']}",
                                 time=f"{t.get('duration_s', 0):.2f}")
            props = ET.SubElement(case, "properties")
            for key in ("status", "value", "unit", "threshold", "doc"):
                if t.get(key) not in (None, ""):
                    ET.SubElement(props, "property", name=key, value=str(t[key]))
            if t["status"] == "fail":
                ET.SubElement(case, "failure", message=t.get("details", "")[:500], type="AssertionError").text = \
                    t.get("details", "")
            elif t["status"] == "skip":
                ET.SubElement(case, "skipped", message=t.get("details", ""))
            out_lines = [f"claim: {t.get('claim', '')}", f"status: {t['status']}", f"details: {t.get('details', '')}"]
            out_lines += [f"evidence: {e}" for e in t.get("evidence", [])]
            ET.SubElement(case, "system-out").text = "\n".join(out_lines)
    ET.indent(suites)
    ET.ElementTree(suites).write(path, encoding="utf-8", xml_declaration=True)


def write_step_summary(doc):
    """Markdown result table on the GitHub Actions run page (redacted data)."""
    path = env("GITHUB_STEP_SUMMARY")
    if not path:
        return
    icon = {"pass": "✅", "fail": "❌", "warn": "⚠️", "skip": "⏭️", "info": "ℹ️"}
    env_ = doc.get("environment", {})
    lines = [f"## 1+1 MicroShift failover: {icon.get(doc['verdict'], '')} {doc['verdict'].upper()}", "",
             f"MicroShift `{env_.get('microshift')}` · keepalived `{env_.get('keepalived')}` · {env_.get('rhel', '')}"
             f" · replication mode `{doc.get('replication_mode')}`",
             "", "| Test | Result | Measured | Details |", "|---|---|---|---|"]
    for t in doc["tests"]:
        measured = f"{t['value']} {t.get('unit') or ''}".strip() if t.get("value") is not None else ""
        details = t.get("details", "").replace("|", "\\|")
        lines.append(f"| **{t['id']}** {t['title']} | {icon.get(t['status'], '')} {t['status']} | {measured} "
                     f"| {details} |")
    store = doc.get("store") or {}
    if store:
        lines += ["", f"**Stateful store:** {store.get('acked')} acked writes, {store.get('lost')} lost, "
                  f"{store.get('duplicates')} duplicates, failover write gap {store.get('failover_unavailable_s')} s, "
                  f"failback catch-up {store.get('catchup_s')} s"]
    lat = (doc.get("app_metrics") or {}).get("client") or {}
    if lat:
        lines += ["", "**Client latency p50 / p95 (ms):** " + " · ".join(
            f"{k} {v['p50']} / {v['p95']}" for k, v in sorted(lat.items()) if v)]
    lines += ["", "Dashboard: https://arthur-r-oliveira.github.io/1n1-microshift-ci/"]
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def register_redactions(ctx):
    for i, h in enumerate((ctx.node0, ctx.node1), 1):
        label = f"node{i:02d}"
        route = out(h, "ip -o route get 1.1.1.1")
        src = re.search(r" src (\S+)", route)
        via = re.search(r" via (\S+)", route)
        REDACT.add(ctx.names[h], label)
        REDACT.add(h, label)
        REDACT.add(h.split(".")[0], label)
        REDACT.add(out(h, "hostname -s"), label)
        if src:
            ctx.node_ip[h] = src.group(1)
            REDACT.add(src.group(1), f"<{label}-ip>")
        if via:
            REDACT.add(via.group(1), "<gateway>")
        if "." in h:
            REDACT.add(h.split(".", 1)[1], "<domain>")
    REDACT.add(ctx.vip, "<vip1>")
    REDACT.add(env("VIP2_ADDRESS"), "<vip2>")
    # Extra lab networks: each node's address there, found by interface name.
    for net, var in (("repl", "REPL_IF"), ("isla", "ISLAND_A_IF"), ("islb", "ISLAND_B_IF"), ("prp", None)):
        iface = env(var) if var else "prp0"
        if not iface:
            continue
        for i, h in enumerate((ctx.node0, ctx.node1), 1):
            m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", out(h, f"ip -4 -o addr show dev {iface} 2>/dev/null || true"))
            if m:
                ctx.net_ip[net][h] = m.group(1)
                REDACT.add(m.group(1), f"<node{i:02d}-{net}-ip>")
    for label, var in (("client-a", "CLIENT_A_HOST"), ("client-b", "CLIENT_B_HOST")):
        h = env(var)
        if h:
            REDACT.add(h, label)


DEFAULT_GROUPS = "static,failover,stateful,opcua,splitbrain,direct,prp,gitops,maintenance,links"


def select_groups(only, skip, extras):
    """Groups to run: --only (or the defaults, plus extras,edge with --extras), minus --skip."""
    groups = set((only or DEFAULT_GROUPS + (",extras,edge" if extras else "")).split(","))
    return groups - {g.strip() for g in (skip or "").split(",") if g.strip()}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results-dir", default="results")
    ap.add_argument("--extras", action="store_true", help="run disruptive scenarios beyond the docs (T12, T17, T25)")
    ap.add_argument("--only", help="comma-separated test groups: "
                                   "static,failover,stateful,opcua,splitbrain,direct,prp,gitops,maintenance,links,extras,edge")
    ap.add_argument("--skip", default=env("SKIP_TEST_GROUPS", ""),
                    help="comma-separated test groups to leave out, e.g. prp (default: $SKIP_TEST_GROUPS)")
    args = ap.parse_args()
    ctx = Ctx(args)
    groups = select_groups(args.only, args.skip, args.extras)

    started = datetime.datetime.now(datetime.timezone.utc)
    for h in (ctx.node0, ctx.node1):
        ctx.names[h] = out(h, f"{OC} get nodes -o jsonpath='{{.items[0].metadata.name}}'")
        ctx.iface[h] = out(h, "ip -o route get 1.1.1.1 | sed -n 's/.* dev \\([^ ]*\\).*/\\1/p'")
    register_redactions(ctx)

    tests, errors = [], []
    hosts = {"node01": ctx.node0, "node02": ctx.node1}
    t_run = time.time()
    sampler = resources.start(hosts, float(env("RESOURCE_SAMPLE_S", "5")))
    poll_s = float(env("APP_METRICS_S", "2"))
    poller = app_metrics.Poller({"node01": ctx.node_ip[ctx.node0], "node02": ctx.node_ip[ctx.node1]}, poll_s).start()
    prober = probe.Prober(probe.default_targets(ctx.vip, ctx.route_host), ctx.interval).start()

    def run(group, fn, *a):
        if group not in groups:
            return
        CURRENT.update(group=group, since=time.time())
        try:
            r = fn(*a)
            tests.extend(r if isinstance(r, list) else [r])
        except Exception as e:  # keep going; a crashed group is reported as an error
            errors.append(f"{group}: {e}")
            tests.append(result(f"ERR-{group}", f"Test group '{group}' crashed", "", "-", "fail", str(e)))

    try:
        run("static", t01_keepalived_source, ctx)
        run("static", t02_independent_nodes, ctx)
        run("static", t03_roles, ctx)
        run("failover", failover_tests, ctx, prober)
        run("stateful", stateful_tests, ctx, prober)
        run("opcua", opcua_tests, ctx, prober)
        run("splitbrain", splitbrain_tests, ctx, prober)
        run("direct", direct_tests, ctx, prober)
        run("prp", prp_tests, ctx, prober)
        run("gitops", t09_gitops, ctx)
        run("maintenance", t10_simultaneous_maintenance, ctx, prober)
        run("links", t11_links, ctx)
        run("extras", t12_extras, ctx, prober)
        run("extras", t17_store_partition, ctx, prober)
        run("edge", t25_edge_collapse, ctx, prober)
        if groups & {"failover", "stateful", "opcua", "splitbrain", "direct", "prp", "maintenance", "extras", "edge"}:
            try:
                ensure_baseline(ctx, prober)
            except Exception as e:
                errors.append(f"final baseline: {e}")
    finally:
        prober.stop()
        usage = resources.collect(hosts, sampler, t_run) if sampler else {}
        poller.stop()
        for target in {sm.target for sm in prober.snapshot()}:
            ctx.latency[f"probe:{target}"] = [sm.latency_ms for sm in prober.snapshot(target) if sm.ok]
        appm = app_metrics.summarize(poller.rows, t_run, ctx.latency, poll_s)

    gating = [t for t in tests if t["status"] in ("pass", "fail")]
    verdict = "fail" if any(t["status"] == "fail" for t in gating) else "pass"
    doc = {
        "schema": 1,
        "run_id": env("GITHUB_RUN_ID", started.strftime("local-%Y%m%d%H%M%S")),
        "run_number": env("GITHUB_RUN_NUMBER"),
        "run_url": (f"{env('GITHUB_SERVER_URL')}/{env('GITHUB_REPOSITORY')}/actions/runs/{env('GITHUB_RUN_ID')}"
                    if env("GITHUB_RUN_ID") else None),
        "sha": env("GITHUB_SHA"),
        "ref": env("GITHUB_REF_NAME"),
        "event": env("GITHUB_EVENT_NAME", "manual"),
        "started": started.isoformat(timespec="seconds"),
        "finished": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "verdict": verdict,
        "environment": environment_info(ctx),
        "client": {"probe_interval_ms": int(ctx.interval * 1000), "rtt_ms": client_rtt(ctx),
                   "threshold_s": ctx.threshold, "claimed_s": ctx.claimed,
                   "keepalived_virtual_server_requested": env("KEEPALIVED_VIRTUAL_SERVER", "false").lower() == "true",
                   "keepalived_virtual_server": ctx.keepalived_conf.get("virtual_server"),
                   "keepalived_conf_sha256": ctx.keepalived_conf.get("sha256")},
        "tests": tests,
        "timelines": ctx.timelines,
        "logs": ctx.logs,
        "store": ctx.store,
        "opcua": ctx.opcua,
        "replication_mode": ctx.mode,
        # prp0 deployed (role prp): T27 ran or could run. VRRP and replication are unaffected.
        "prp_enabled": prp_on(ctx),
        "splitbrain": ctx.splitbrain,
        "direct": ctx.direct,
        "prp": ctx.prp,
        "edge": ctx.edge,
        "app_metrics": appm,
        "resources": {"t0": t_run, "nodes": usage,
                      "events": [{"name": e["name"], "t": round(e["t"] - t_run, 1)} for e in ctx.events]},
        "errors": errors,
    }
    raw_json = json.dumps(doc, indent=1)
    (ctx.raw / "results.json").write_text(raw_json)
    public_json = REDACT(raw_json)
    (ctx.out / "results.json").write_text(public_json)
    # Reports are generated from the redacted results only.
    public = json.loads(public_json)
    write_junit(public, ctx.out / "junit.xml")
    write_step_summary(public)
    print(f"raw evidence (not published): {ctx.raw}")
    print(f"\nverdict: {verdict}  ({sum(t['status'] == 'pass' for t in tests)} pass, "
          f"{sum(t['status'] == 'fail' for t in tests)} fail, {len(tests)} total)")
    return 0 if verdict == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
