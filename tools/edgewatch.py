#!/usr/bin/env python3
"""One terminal screen for both nodes and their pods during an edge-collapse
demo: trigger the runaway app and watch the fences hold.

    set -a; . ~/.config/ushift-lab/env; set +a; tools/edgewatch.py   # local KVM lab
    NODE0_HOST=.. NODE1_HOST=.. VIP_ADDRESS=.. tools/edgewatch.py

Every 2 s (over SSH, stdlib only on both ends) it shows, per node:
  - CPU busy per core, split into platform (reserved, Ring 1) and app cores
  - memory available, pressure (PSI) for cpu/memory/io, /var free (Ring 2)
  - MicroShift (with etcd) memory, node Disk/MemoryPressure
  - per pod: CPU (millicores), memory working set, restarts, last end reason
and from this workstation: API /readyz latency on both nodes, which node
serves the VIP, and the PLC roles.

Keys: m = memory leak, c = CPU spike (60 s), d = disk fill (400 MiB),
r = restart the buggy pod, q = quit. Triggers hit node01's pod.
Read-only otherwise. Output holds host names: for operators, not publishing.
"""
import concurrent.futures
import json
import os
import select
import ssl
import subprocess
import sys
import termios
import time
import tty
import urllib.request

NS = ("dotnet-buggy-app", "opcua-plc", "replicated-store", "failover-probe")
BUGGY_PORT = 30881
OC = "oc --kubeconfig /var/lib/microshift/resources/kubeadmin/kubeconfig"
INTERVAL = float(os.environ.get("WATCH_INTERVAL_S", "2"))

# Runs on the node (python3, stdlib). Raw counters; rates are computed here.
NODE_PY = r'''
import json, os, subprocess
def sh(c):
    try: return subprocess.run(c, shell=True, capture_output=True, text=True, timeout=8).stdout
    except Exception: return ""
cpus = {}
for ln in open("/proc/stat"):
    if ln.startswith("cpu") and ln[3].isdigit():
        f = ln.split(); v = list(map(int, f[1:9]))
        cpus[f[0][3:]] = [v[0]+v[1]+v[2]+v[5]+v[6]+v[7], sum(v)]
mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo")}
psi = {}
for r in ("cpu", "memory", "io"):
    try: psi[r] = float(open(f"/proc/pressure/{r}").readline().split()[1].split("=")[1])
    except Exception: psi[r] = None  # RHEL 9 boots with psi=0 unless the kernel argument psi=1 is set
st = os.statvfs("/var")
reserved = ""
try: reserved = json.load(open("/etc/kubernetes/openshift-workload-pinning"))["management"]["cpuset"]
except Exception: pass
stats = json.loads(sh("crictl stats -o json") or "{}").get("stats", [])
ps = json.loads(sh("crictl ps -a -o json") or "{}").get("containers", [])
pods = {}
for s in stats:
    lb = s["attributes"].get("labels", {})
    ns = lb.get("io.kubernetes.pod.namespace")
    if ns not in NSLIST: continue
    pods[s["attributes"]["id"]] = {"ns": ns, "pod": lb.get("io.kubernetes.pod.name"),
        "name": s["attributes"]["metadata"]["name"],
        "cpu_ns": int(((s.get("cpu") or {}).get("usageCoreNanoSeconds") or {}).get("value", 0)),
        "mem": int(((s.get("memory") or {}).get("workingSetBytes") or {}).get("value", 0))}
last = {}
for c in sorted(ps, key=lambda c: int(c.get("createdAt", 0))):
    ns = c.get("labels", {}).get("io.kubernetes.pod.namespace")
    if ns not in NSLIST: continue
    key = (ns, c["metadata"]["name"])
    if c["state"] == "CONTAINER_EXITED":
        r = sh("crictl inspect -o go-template --template '{{.status.reason}} {{.status.exitCode}}' " + c["id"]).strip()
        last[key] = r
    if c["state"] == "CONTAINER_RUNNING":
        for p in pods.values():
            if (p["ns"], p["name"]) == key: p["attempt"] = c["metadata"].get("attempt", 0)
for p in pods.values():
    p["last"] = last.get((p["ns"], p["name"]), "")
cond = sh(OC + " get nodes -o jsonpath='{range .items[0].status.conditions[*]}{.type}={.status} {end}'")
print(json.dumps({"cpus": cpus, "reserved": reserved, "mem_total": mem["MemTotal"], "mem_avail": mem["MemAvailable"],
    "psi": psi, "var_free_pct": round(100 * st.f_bavail / st.f_blocks, 1),
    "ms_mem": sh("systemctl show -p MemoryCurrent --value microshift").strip(),
    "cond": cond, "pods": list(pods.values()), "t": __import__("time").time()}))
'''.replace("NSLIST", repr(NS)).replace("OC +", repr(OC) + " +")

INSECURE = ssl.create_default_context()
INSECURE.check_hostname = False
INSECURE.verify_mode = ssl.CERT_NONE
# The KVM lab's hosts are ssh_config aliases: LAB_SSH_CONFIG names that file.
SSH_CONFIG = ["-F", os.environ["LAB_SSH_CONFIG"]] if os.environ.get("LAB_SSH_CONFIG") else []


def ssh(host, cmd, stdin=None, timeout=15):
    r = subprocess.run(["ssh", *SSH_CONFIG, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", f"root@{host}", cmd],
                       input=stdin, capture_output=True, text=True, timeout=timeout)
    return r.stdout


def node_sample(host):
    try:
        return json.loads(ssh(host, "python3 -", NODE_PY))
    except Exception as e:
        return {"error": type(e).__name__}


def http(url, timeout=2, ctx=None):
    t = time.time()
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=ctx) as r:
            return r.status, r.read(8192).decode(errors="replace"), (time.time() - t) * 1000
    except urllib.error.HTTPError as e:
        return e.code, "", (time.time() - t) * 1000
    except Exception as e:
        return None, type(e).__name__, (time.time() - t) * 1000


def cpuset(spec):
    out = set()
    for part in filter(None, spec.split(",")):
        a, _, b = part.partition("-")
        out.update(range(int(a), int(b or a) + 1))
    return out


def bar(pct, width=10):
    n = max(0, min(width, round((pct or 0) / 100 * width)))
    return "#" * n + "." * (width - n)


def color(s, code):
    return f"\033[{code}m{s}\033[0m" if sys.stdout.isatty() else s


class Watch:
    def __init__(self, hosts, vip):
        self.hosts, self.vip = hosts, vip
        self.ip = {h: ssh(h, "ip -o route get 1.1.1.1 | sed -n 's/.* src \\([^ ]*\\).*/\\1/p'").strip() for h in hosts}
        self.prev = {}
        self.log = []
        self.pool = concurrent.futures.ThreadPoolExecutor(8)

    def note(self, msg):
        self.log = (self.log + [f"{time.strftime('%H:%M:%S')} {msg}"])[-6:]

    def trigger(self, key):
        h = self.hosts[0]
        paths = {"m": "/triggerMemoryLeak", "c": "/triggerCpuSpike?seconds=60&threads=4", "d": "/triggerDiskFill?mb=400&path=/tmp"}
        if key in paths:
            code, body, _ = http(f"http://{self.ip[h]}:{BUGGY_PORT}{paths[key]}", timeout=3)
            self.note(f"trigger {paths[key]} -> {code or 'sent (no answer: the leak never replies)'} {body[:60]}")
        elif key == "r":
            self.pool.submit(ssh, h, f"{OC} -n dotnet-buggy-app delete pods --all --wait=false")
            self.note("restarting the buggy pod on node01")

    def render(self, nodes, api, vip, plc):
        lines = [color(f" edge-collapse watch  {time.strftime('%H:%M:%S')}   every {INTERVAL:g}s   "
                       "[m]emory leak  [c]pu spike  [d]isk fill  [r]estart buggy pod  [q]uit", "1;37;44"), ""]
        lines.append(f" VIP {self.vip} served by: {vip}     PLC: {plc}")
        for h, s in zip(self.hosts, nodes):
            lines.append("")
            if "error" in s:
                lines.append(color(f" {h}: unreachable ({s['error']})", "31"))
                continue
            code, ms = api[h]
            api_s = color(f"/readyz {code} {ms:5.0f} ms", "32" if code == 200 else "31")
            reserved = cpuset(s.get("reserved") or "")
            prev = self.prev.get(h)
            cores, plat, app = [], [], []
            for c, (busy, total) in sorted(s["cpus"].items(), key=lambda x: int(x[0])):
                pct = None
                if prev and c in prev["cpus"]:
                    db, dt = busy - prev["cpus"][c][0], total - prev["cpus"][c][1]
                    pct = 100 * db / dt if dt else 0
                tag = "P" if int(c) in reserved else "A"
                (plat if tag == "P" else app).append(pct or 0)
                cores.append(f"{tag}{c} {bar(pct, 8)} {pct or 0:3.0f}%")
            mem_pct = 100 * (1 - s["mem_avail"] / s["mem_total"])
            ms_mem = int(s["ms_mem"]) / 2**20 if s["ms_mem"].isdigit() else 0
            lines.append(color(f" {h}", "1") + f"   {api_s}   {s['cond'].strip()}")
            lines.append("   CPU  " + "   ".join(cores) + "    (P = platform, Ring 1; A = apps)")
            psi = s["psi"]
            psi_s = ("PSI off (kernel arg psi=1 to enable)" if all(v is None for v in psi.values()) else
                     f"PSI some avg10 cpu {psi['cpu']} mem {psi['memory']} io {psi['io']}")
            lines.append(f"   MEM  {bar(mem_pct)} {mem_pct:4.1f}% used, {s['mem_avail'] / 2**20:5.1f} GiB free   "
                         f"microshift+etcd {ms_mem:6.0f} MiB   {psi_s}   /var free {s['var_free_pct']}%")
            lines.append(f"   {'NAMESPACE/POD:CONTAINER':46} {'CPU m':>6} {'MEM MiB':>8} {'RESTARTS':>8}  LAST END")
            pp = {p["pod"] + "/" + p["name"]: p for p in (prev or {}).get("pods", [])}
            for p in sorted(s["pods"], key=lambda p: (p["ns"], p["pod"])):
                key = p["pod"] + "/" + p["name"]
                cpu_m = ""
                if key in pp and s["t"] > prev["t"]:
                    cpu_m = f"{(p['cpu_ns'] - pp[key]['cpu_ns']) / 1e6 / (s['t'] - prev['t']):6.0f}"
                last = p.get("last", "")
                last = color(last, "31") if "OOMKilled" in last else last
                label = f"{p['ns']}/{p['pod'][:22]}:{p['name']}"
                lines.append(f"   {label[:46]:46} {cpu_m:>6} {p['mem'] / 2**20:8.0f} "
                             f"{p.get('attempt', 0):>8}  {last}")
            self.prev[h] = s
        lines += ["", " events:"] + [f"   {x}" for x in self.log]
        sys.stdout.write("\033[H\033[2J" + "\n".join(lines) + "\n")
        sys.stdout.flush()

    def tick(self):
        nodes_f = [self.pool.submit(node_sample, h) for h in self.hosts]
        api_f = {h: self.pool.submit(http, f"https://{self.ip[h]}:6443/readyz", 2, INSECURE) for h in self.hosts}
        vip_f = self.pool.submit(http, f"http://{self.vip}:30080/", 2)
        plc_f = {h: self.pool.submit(http, f"http://{self.ip[h]}:30485/status", 2) for h in self.hosts}
        nodes = [f.result() for f in nodes_f]
        api = {h: (f.result()[0], f.result()[2]) for h, f in api_f.items()}
        code, body, _ = vip_f.result()
        vip = body.split("node=")[1].split()[0] if code == 200 and "node=" in body else color(f"no answer ({code or body})", "31")
        roles = []
        for h, f in plc_f.items():
            c, b, _ = f.result()
            try:
                roles.append(f"{h} {json.loads(b)['role']}")
            except Exception:
                roles.append(f"{h} ?")
        self.render(nodes, api, vip, ", ".join(roles))


def main():
    hosts = [os.environ.get("NODE0_HOST"), os.environ.get("NODE1_HOST")]
    vip = os.environ.get("VIP_ADDRESS")
    if not all(hosts) or not vip:
        sys.exit("NODE0_HOST, NODE1_HOST and VIP_ADDRESS must be set (load the lab env file: see OPERATIONS.md)")
    w = Watch(hosts, vip)
    tty_ok = sys.stdin.isatty()
    old = termios.tcgetattr(sys.stdin) if tty_ok else None
    try:
        if tty_ok:
            tty.setcbreak(sys.stdin.fileno())
        while True:
            t0 = time.time()
            w.tick()
            while time.time() - t0 < INTERVAL:
                r, _, _ = select.select([sys.stdin] if tty_ok else [], [], [], max(0.0, INTERVAL - (time.time() - t0)))
                if r:
                    k = sys.stdin.read(1).lower()
                    if k == "q":
                        return
                    w.trigger(k)
    except KeyboardInterrupt:
        pass
    finally:
        if old:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old)


if __name__ == "__main__":
    main()
