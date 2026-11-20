#!/usr/bin/env python3
"""Resource sampler that runs on a node during a test run (stdlib, Python 3.9).

    node_sampler.py <out.jsonl> [interval_s]

Every interval it appends one JSON line with the usage of each layer since
the previous sample:

  cpu_m      CPU in millicores (1000 = one core busy)
  mem_mb     memory: working set (memory.current - inactive_file) for a
             cgroup, MemTotal - MemAvailable for the node
  io_r/io_w  block IO in KB/s (cgroup io.stat; /proc/diskstats for the node)

Layers: node (whole host), keepalived, microshift (MicroShift and its etcd),
crio (CRI-O and conmon), ovs (Open vSwitch), platform-pods (pods in other
namespaces), app:<namespace> (our workloads), and os = node minus all of them
(kernel, systemd, sshd, chrony, ...). Plus network KB/s per NIC and disk and
LVM volume group usage.
"""
import glob
import json
import os
import re
import subprocess
import sys
import time

CG = "/sys/fs/cgroup"
APPS = ("failover-probe", "replicated-store", "opcua-plc", "dotnet-buggy-app")
CLK = os.sysconf("SC_CLK_TCK")
DISK_RE = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+)$")


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def cg_counters(path):
    """Cumulative CPU usec and IO bytes, and the current working set of a cgroup."""
    cpu = re.search(r"usage_usec (\d+)", read(path + "/cpu.stat"))
    rb = wb = 0
    for ln in read(path + "/io.stat").splitlines():
        m = dict(kv.split("=") for kv in ln.split()[1:] if "=" in kv)
        rb += int(m.get("rbytes", 0))
        wb += int(m.get("wbytes", 0))
    cur = int(read(path + "/memory.current", "0").strip() or 0)
    inactive = re.search(r"^inactive_file (\d+)", read(path + "/memory.stat"), re.M)
    ws = max(0, cur - (int(inactive.group(1)) if inactive else 0))
    return {"cpu": int(cpu.group(1)) if cpu else 0, "r": rb, "w": wb, "mem": ws}


def unit_layer(name):
    if name.startswith("keepalived"):
        return "keepalived"
    if name.startswith("microshift"):
        return "microshift"
    if name.startswith("crio"):
        return "crio"
    if name.startswith("ovs") or name.startswith("openvswitch"):
        return "ovs"
    return None


pod_names = {"t": 0.0, "map": {}}


def pod_layer(uid):
    if time.time() - pod_names["t"] > 30:
        pod_names["t"] = time.time()
        try:
            out = subprocess.run(["crictl", "pods", "-o", "json"], capture_output=True, text=True, timeout=10).stdout
            pod_names["map"] = {p["metadata"]["uid"].replace("-", "_"): p["metadata"]["namespace"]
                                for p in json.loads(out or "{}").get("items", [])}
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    ns = pod_names["map"].get(uid)
    if ns in APPS:
        return f"app:{ns}"
    return "platform-pods"


def cgroups():
    """{cgroup path: layer} for every cgroup we attribute."""
    out = {}
    for p in glob.glob(f"{CG}/system.slice/*"):
        layer = unit_layer(os.path.basename(p))
        if layer and os.path.isdir(p):
            out[p] = layer
    for p in glob.glob(f"{CG}/kubepods.slice/**/kubepods-*pod*.slice", recursive=True):
        m = re.search(r"pod([0-9a-f_]+)\.slice$", p)
        if m:
            out[p] = pod_layer(m.group(1))
    return out


def node_counters():
    f = read("/proc/stat").split("\n", 1)[0].split()[1:]
    j = [int(x) for x in f]
    idle = j[3] + (j[4] if len(j) > 4 else 0)
    cpu = (sum(j[:8]) - idle) * 1_000_000 // CLK
    mi = dict((ln.split(":")[0], int(ln.split()[1])) for ln in read("/proc/meminfo").splitlines() if ":" in ln)
    rb = wb = 0
    for ln in read("/proc/diskstats").splitlines():
        p = ln.split()
        if len(p) > 9 and DISK_RE.match(p[2]):
            rb += int(p[5]) * 512
            wb += int(p[9]) * 512
    net = {}
    for ln in read("/proc/net/dev").splitlines()[2:]:
        name, data = ln.split(":", 1)
        name, d = name.strip(), data.split()
        if name.startswith(("ens", "eth", "eno", "enp", "br-ex")):
            net[name] = (int(d[0]), int(d[8]))
    return {"cpu": cpu, "r": rb, "w": wb, "mem": (mi["MemTotal"] - mi["MemAvailable"]) * 1024}, net


def storage():
    fs = {}
    for mnt in ("/", "/var"):
        try:
            s = os.statvfs(mnt)
            fs[mnt] = [round((s.f_blocks - s.f_bfree) * s.f_frsize / 2**30, 2), round(s.f_blocks * s.f_frsize / 2**30, 2)]
        except OSError:
            pass
    vg = None
    try:
        o = subprocess.run(["vgs", "--noheadings", "--units", "g", "--nosuffix", "-o", "vg_name,vg_free,vg_size"],
                           capture_output=True, text=True, timeout=10).stdout.split()
        if len(o) >= 3:
            vg = {"name": o[0], "free_gb": float(o[1]), "size_gb": float(o[2])}
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return fs, vg


def main():
    path, interval = sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 5.0
    meminfo = read("/proc/meminfo")
    head = {"type": "head", "ncpu": os.cpu_count(), "interval_s": interval,
            "mem_total_mb": int(re.search(r"MemTotal:\s+(\d+)", meminfo).group(1)) // 1024}
    with open(path, "a") as f:
        f.write(json.dumps(head) + "\n")
    prev_t, prev_cg, (prev_node, prev_net) = time.time(), {}, node_counters()
    n = 0
    while True:
        time.sleep(interval)
        t = time.time()
        dt = t - prev_t
        cur_cg = {p: (layer, cg_counters(p)) for p, layer in cgroups().items()}
        node, net = node_counters()
        layers = {}

        def add(layer, cpu_us, r, w, mem):
            a = layers.setdefault(layer, {"cpu_m": 0.0, "mem_mb": 0.0, "io_r": 0.0, "io_w": 0.0})
            a["cpu_m"] += cpu_us / dt / 1000
            a["io_r"] += r / dt / 1024
            a["io_w"] += w / dt / 1024
            a["mem_mb"] += mem / 2**20

        for p, (layer, c) in cur_cg.items():
            old = prev_cg[p][1] if p in prev_cg else c
            # A cgroup that appeared during the interval counts from the next sample.
            add(layer, max(0, c["cpu"] - old["cpu"]), max(0, c["r"] - old["r"]), max(0, c["w"] - old["w"]), c["mem"])
        add("node", node["cpu"] - prev_node["cpu"], node["r"] - prev_node["r"], node["w"] - prev_node["w"],
            node["mem"])
        tot = layers["node"]
        rest = {k: max(0.0, tot[k] - sum(v[k] for name, v in layers.items() if name != "node")) for k in tot}
        layers["os"] = rest
        rec = {"t": round(t, 2), "layers": {k: {m: round(x, 1) for m, x in v.items()} for k, v in layers.items()},
               "net": {i: [round((v[0] - prev_net[i][0]) / dt / 1024, 1), round((v[1] - prev_net[i][1]) / dt / 1024, 1)]
                       for i, v in net.items() if i in prev_net}}
        if n % 6 == 0:
            rec["fs"], rec["vg"] = storage()
        with open(path, "a") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        prev_t, prev_cg, prev_node, prev_net = t, cur_cg, node, net
        n += 1


if __name__ == "__main__":
    main()
