# High-level design

## 1. Purpose and scope

[KCS 7127121](https://access.redhat.com/solutions/7127121) explains how to get redundancy from two Red Hat build of MicroShift nodes: MicroShift doesn't cluster, so two independent instances sit behind a Keepalived virtual IP (VIP) on the RHEL base OS. A GitOps agent keeps them consistent, and stateful applications replicate their own data.

This project checks that guidance **on a weekly schedule on real hardware**:
- it installs the pattern from scratch;
- it injects failures (planned failover/failback, maintenance, node loss, link cuts, application failure, split brain);
- it measures what clients see, and the resources each layer uses;
- it publishes the results.

That turns the article's statements ("~3 seconds of failover", "transparent failback", "the application's responsibility") into numbers that are re-checked on every run.

**In scope:**
- the 1+1 pattern on RHEL 9 with MicroShift 4.22, keepalived from RHEL AppStream, and microshift-gitops;
- three workloads: stateless, a replicated store, and a simulated OPC-UA PLC;
- two ways for the stateful workloads to reconcile after a split brain (**single-writer** and **islands**), alternated per run;
- the client-side measurements, application metrics (write latency, replication lag and round trip), and resource usage per layer (OS, keepalived, MicroShift, applications);
- reporting (dashboard, JUnit, logs).

The current scope is an MVP for the **HA and replication behaviour** of the 1+1 pattern. OPC UA security and compliance, and workload hardening beyond the image defaults, come later.

**Out of scope:** OpenShift multi-node topologies (TNA, TNF, 3-node), shared storage, and production hardening of the sample workloads.

## 2. Context

```mermaid
flowchart LR
  dev["Engineer / KCS author"] -- "push, dispatch,<br/>read results" --> gh["GitHub<br/>repo · Actions"]
  gh -- "jobs" --> runner["Bastion VM<br/>self-hosted runner + clients"]
  runner -- "Ansible over SSH" --> nodes["Two RHEL nodes<br/>MicroShift + keepalived"]
  runner -- "client traffic through the VIP" --> nodes
  nodes -- "Argo CD pulls apps/<br/>(read-only deploy key)" --> gh
  runner -- "redacted results" --> gh
  runner -- "lab dashboard (httpd :8008)" --> dev
```

| Actor or system | Role |
|---|---|
| GitHub repository | Code, the workflow, secrets, the `gh-pages` branch (dashboard data) |
| Bastion VM (lab network) | Self-hosted Actions runner; the **client** side of every measurement; serves the lab dashboard |
| Node 01, Node 02 (RHEL 9) | MicroShift, keepalived, microshift-gitops and the workloads; Node 01 is the VRRP primary (priority 100) |
| Red Hat CDN, registries, PyPI | Packages, images, the `asyncua` library for the PLC |

## 3. Architecture

```mermaid
flowchart TB
  subgraph bastion["Runner host (KVM workstation since 19 Nov 2026)"]
    runner["Actions runner<br/>Ansible · run_tests.py · resources.py"]
    clients["Clients<br/>probe.py · store_client.py · opcua_client.py"]
    seg["Segment clients (T24)<br/>A → Node 01 · B → Node 02"]
  end
  vip(("VIP1<br/>(dedicated NIC)"))
  subgraph n1["Node 01 · priority 100"]
    ka1["keepalived"]
    w1["failover-probe · replicated-store · opcua-plc"]
    pv1[("LVMS PVCs")]
    s1["node_sampler<br/>(transient unit)"]
  end
  subgraph n2["Node 02 · priority 99"]
    ka2["keepalived"]
    w2["failover-probe · replicated-store · opcua-plc"]
    pv2[("LVMS PVCs")]
    s2["node_sampler<br/>(transient unit)"]
  end
  clients --> vip
  vip == "MASTER" ==> w1
  vip -. "after failover" .-> w2
  seg -. "node IP" .-> w1 & w2
  ka1 <-- "VRRP (unicast)" --> ka2
  w1 <-- "store replication (HTTP)<br/>PLC replication (OPC-UA)" --> w2
  w1 --- pv1
  w2 --- pv2
  runner -. "deploy · test · teardown" .-> n1 & n2
```

| Component | Responsibility |
|---|---|
| **Ansible** (`ansible/`) | Host preparation (NTP, VIP NIC, IPv6, storage), MicroShift with LVMS, keepalived, microshift-gitops, workload bootstrap, teardown |
| **keepalived** | Holds the VIP on the primary; the health check (`MicroShift_keepalived_check`, every 2 s) moves it on failure; hooks tell the applications their role |
| **Argo CD** (microshift-gitops) | One per node; syncs `apps/` from this repository over SSH with a read-only deploy key |
| **failover-probe** | Stateless: nginx and a TCP responder that answer with the serving node's name (Route :80, NodePorts 30080 and 30400) |
| **replicated-store** | Stateful example: an append-only log on an LVMS PVC, replicated to the peer over HTTP, with catch-up on failback |
| **opcua-plc** | Industrial example: a simulated PLC on OPC-UA. State, setpoint journal and status are replicated **over OPC-UA**. |
| **Test runner** (`tools/run_tests.py`) | Injects failures, measures with the client tools, and writes redacted results, JUnit and evidence |
| **Resource sampler** (`tools/node_sampler.py`, `tools/resources.py`) | Runs on each node during the tests as a transient systemd unit; reads cgroups and `/proc` every 5 s; summarized per layer |
| **Unit tests** (`tests/`) | Replication rules and a two-instance split brain on localhost; run in the lint job, before anything is deployed |
| **Dashboard** (`dashboard/`) | Static site: a cross-run overview and per-run deep dive. Published to `gh-pages`, the lab httpd and an artifact. |
| **CI workflow** | lint → deploy (fresh install) → test → publish → teardown → queue the next run |

## 4. Main flows

### 4.1 One CI run

```mermaid
flowchart LR
  t["dispatch · push · cron"] --> lint["lint<br/>+ unit tests"] --> deploy["deploy<br/>fresh install"] --> test["test<br/>T01–T25"] --> publish --> teardown["teardown<br/>(always)"] --> next["next<br/>queue the next run"]
```

Each run installs everything from scratch and removes it at the end, so every run proves a clean install. Runs are serialized by a concurrency group. Since Dec 2026 they run weekly (Mondays 16:30 Europe/Lisbon) plus pushes and manual runs; the `next` job, which kept them back to back at about 3 per hour, is opt-in (`CONTINUOUS_RUNS=true`). Odd run numbers test the **single-writer** replication mode, even ones **islands** (section 4.4).

### 4.2 Failover and failback (VRRP)

VRRP elects the master by priority [RFC3768] (keepalived defaults to VRRPv2; current VRRPv3 is [RFC9568]).

1. MicroShift stops on Node 01. Within ≤ 2 s the health check fails, Node 01 enters FAULT and sends a priority-0 advertisement.
2. Node 02 becomes MASTER, adds the VIP and sends gratuitous ARPs [RFC5227]. Clients reconnect to Node 02.
3. When MicroShift is back on Node 01, the check passes and Node 01 preempts (priority 100). The VIP returns to it.

### 4.3 Application-level replication

Both stateful workloads use **primary-backup replication** [DS4 §Consistency and replication]. The **active** instance (behind the VIP) persists every write to its PVC, replicates it to the peer synchronously (with a short budget), and re-sends anything unacknowledged in the background. An instance that **becomes active** first catches up from its peer. Writes keep being accepted while the peer is unreachable (availability over consistency during a partition [CAP]). What happens to diverged histories depends on the replication mode (section 4.4).

| | replicated-store | opcua-plc |
|---|---|---|
| Protocol to the client | HTTP (NodePort 30500) | OPC-UA (NodePort 30484): subscriptions plus the `WriteSetpoint` method |
| Replication between instances | HTTP `POST /replicate`, `GET /records` | OPC-UA method calls `Replicate`, `GetJournal` |
| Status exposed | `/stats` | `ServiceLevel` (255 Healthy/active, 100 Degraded/standby, 1 NoData/catching up [OPCUA-P4-SL]), `Peer.*` nodes |
| Role source | keepalived notify and sync hooks | keepalived notify and sync hooks (port 30485) |

### 4.4 Islands and split brain

A **split brain** happens when the nodes can't reach each other but both keep running. VRRP adverts are lost in both directions, so both nodes become MASTER, and both applications become active [DS4 §Fault tolerance]. KCS 7127121 doesn't cover this case. On the flat lab network both nodes then claim the VIP. In a plant, the usual layout is that each node serves its own **physical segment** (a production line, a cell), and the segment can only reach its own node. Each node then keeps running its part of the plant as an **island**.

When the link comes back, the application has to decide what happens to the writes each side took. The CI tests two answers, chosen with `REPLICATION_MODE` and alternated per run:

| | single-writer | islands |
|---|---|---|
| During the split | Both sides accept writes | Both sides accept writes, each from its own segment |
| History model | One log ordered by sequence number; an epoch per promotion | Entries numbered per origin; a version vector per node [VV], [DYNAMO] |
| On heal | The standby **defers to the current active** (node01, which preempts); while both are still active neither yields, and the epoch rule applies only during catch-up. The other side's split-time writes are **discarded and reported** | **Union merge**: nothing is lost. Both sides exchange what the other lacks, in both directions, whatever their role (anti-entropy) |
| Production counter | Continues from the higher value | **G-counter**: per-node increments, summed, so both islands' production counts [CRDT] |
| Setpoint (one value) | Node01's latest | **Last write wins** on (timestamp, node); concurrent writes are logged as conflicts (`SetpointConflicts`) |
| Fits | One writer at a time is a hard requirement (e.g. one controller per actuator) | Each segment must keep running on its own; data is merged afterwards |

```mermaid
sequenceDiagram
  autonumber
  participant A as Segment A client
  participant N1 as Node 01
  participant N2 as Node 02
  participant B as Segment B client
  Note over N1,N2: link cut: VRRP lost both ways, both MASTER
  A->>N1: writes (origin node01, oseq 1..n)
  B->>N2: writes (origin node02, oseq 1..m)
  Note over N1,N2: link back: Node 01 preempts, Node 02 BACKUP
  N1->>N2: Replicate(vv, entries Node 02 lacks)
  N2-->>N1: entries Node 01 lacks
  Note over N1,N2: islands: both hold n+m entries, counter = sum, setpoint LWW<br/>single-writer: Node 02 discards its m entries and reports them
```

Test T24 creates the split by dropping all traffic between the nodes on both nodes at once for 30 s. Two segment-local clients (one per node, addressing the node directly) plus the VIP client keep writing. The test then checks what each mode promises. A finding for the article: the application must merge or discard, and the guidance should say so.

### 4.5 Resource usage

Every run records how much CPU, memory, disk IO and network each layer uses on each node:
- the whole node;
- the OS (everything not attributed below);
- keepalived;
- MicroShift (with etcd);
- CRI-O and Open vSwitch;
- the platform pods;
- each test workload.

A stdlib sampler runs on each node as a transient systemd unit at low CPU weight, so nothing is installed. Every 5 s it reads the cgroup v2 counters of the systemd units and pod slices, plus `/proc` for the node totals, NICs and disks. The dashboard shows the per-layer stack over the run, with the disruptions marked, and per-layer medians across runs.

### 4.6 Application metrics

Two views of the same applications:
- **Client side:** the test clients record the round trip of every acknowledged write (store HTTP writes, PLC `WriteSetpoint` calls) and of every probe request.
- **Application side:** a poller on the runner reads the store's `/stats` and the PLC's `/status` on both nodes every 2 s. It records:
  - replication lag;
  - the time since the last successful peer sync;
  - the replication round trip, as a moving average;
  - writes accepted per second;
  - whether each instance is active.

The dashboard shows them as time series with the disruptions marked, as percentile tables per run, and per replication mode across runs, so the cost of each mode is visible. No metrics stack is installed on the nodes: the poller only reads endpoints the applications already serve.

### 4.7 Layered defense (edge collapse)

A runaway pod on an edge node must not take the control plane, keepalived or the neighbouring apps down with it. Three rings, each enforced where the resource is managed:

| Ring | Resource | Mechanism | Where |
|---|---|---|---|
| 1 | CPU | Workload partitioning: `reservedSystemCPUs` 0–1 for the kubelet, `CPUAffinity` drop-ins for microshift (with etcd), crio, ovs and keepalived, CRI-O pins management pods. App pods share CPUs 2–3 | `ansible/roles/microshift` (`config.yaml.j2`, `partitioning.yml`) |
| 2 | Disk and memory | App PVCs in their own LVM thin pool (VG `apps` on a second disk, or a pool in the root VG); `systemReserved` memory and disk; `evictionHard` on memory, nodefs, inodes and imagefs; container log rotation | `storage.yml`, `lvmd.yaml.j2`, `config.yaml.j2` |
| 3 | Namespace | LimitRange and ResourceQuota (CPU, memory, ephemeral storage, no PVCs), NetworkPolicy, Recreate strategy | `apps/dotnet-buggy-app/` |

No systemd sandboxing (`MemoryMax`, `ProtectSystem`) on `microshift.service`: an OOM inside that unit would kill etcd. The drop-ins set `CPUAffinity` only, and a unit test enforces that.

The runaway workload is [DotNetBuggyApp](https://github.com/arthur-r-oliveira/DotNetBuggyApp), built on Red Hat Hardened .NET images. T25 (weekly run) leaks memory, spikes CPU and fills ephemeral storage on Node 01. Meanwhile it watches the API server's `/readyz` on both nodes, the PLC through the VIP, keepalived's state and MicroShift's restarts. None of this is a KCS 7127121 claim. The results are reported as extras, and no finding is drawn from them until enough runs exist.

**Results so far:** five T25 runs on the local KVM lab on 19 Nov 2026, the last one inside a full-suite run; no CI runs yet. These are single-lab observations, so they're unconfirmed, and `findings.json` has no entry yet.

| Run | Code | T25a | T25b | T25c | T25d | Notes |
|---|---|---|---|---|---|---|
| `local-20261119162059` | `83c9da9` | fail | pass | fail | pass | Leak hit .NET's own heap limit; the full heap broke the disk fill (FAILURES.md #31) |
| `local-20261119162849` | `83c9da9` + #31 fix, uncommitted | pass | pass | fail | pass | Real eviction missed: the pod ended `Succeeded` (#32) |
| `local-20261119163402` | `83c9da9` + #31/#32 fixes, uncommitted | pass | pass | pass | pass | OOMKilled 5.7 s; 575 throttled periods; evicted 48.9 s |
| `local-20261119183445` | `9c7d9e1`, after a host reboot | pass | pass | pass | pass | OOMKilled 7.0 s; 596 throttled periods; evicted 33.8 s |
| `local-20261119235348` | `99219d6`, full suite (T01–T25 with extras) | pass | pass | pass | pass | OOMKilled 5.8 s; 476 throttled periods; evicted 45.1 s. Whole suite: 21 pass, 0 fail (T11, T24 warn; T09 skipped: direct deploy) |

The control-plane view held in all five runs: API `/readyz` was 100% available on both nodes (polled every 200 ms), the PLC's longest gap was 0.2 s, there was no VRRP state change, and MicroShift and etcd never restarted. Runs 2 and 3 used uncommitted fixes; `lab.sh test` now marks such runs `+dirty` in their ref.

## 5. Non-functional design

- **Repeatability:** a fresh install per run, a pinned controller toolchain (`tools/ci-setup.sh`), pinned collections, and pinned image tags for the workloads.
- **Measurement accuracy** (RTO and RPO as defined in [NIST-800-34], measured from the client):
  - clients sample every 100 ms, timestamped at send time;
  - node clocks are synchronized through the `timesync` role (unsynchronized clocks had drifted 2 s apart) [DS4 §Coordination], [RFC5905];
  - the logs of both nodes are shown on one timeline relative to the trigger.
- **Confidentiality:**
  - logs, artifacts and the dashboard are redacted: hostnames, IPs, MACs and the domain become labels;
  - secrets live in GitHub secrets and in a gitignored `.env`;
  - a secret scanner runs in CI and as a pre-commit hook.
- **Security of the self-hosted runner:**
  - it runs as a non-root user;
  - pull requests run only lint, on a GitHub-hosted runner; lab jobs run only for `main`;
  - `publish.py` refuses results that still contain a private IP, a MAC or a lab hostname;
  - Argo CD gets read-only access through a deploy key;
  - workloads run non-root, with dropped capabilities, seccomp and a read-only root filesystem.
- **Testing in layers:** unit tests (replication rules, a localhost split brain) gate every run in seconds, before the lab is touched; the lab tests validate the behaviour on real nodes.
- **Availability of results:** every run publishes, including failed ones. The dashboard keeps 500 runs; artifacts are kept for 30 days.

## 6. Environment and constraints

- **Since 19 Nov 2026 (the KVM lab):** two RHEL 9.8 VMs (4 vCPU, 16 GiB, 120 GiB root, a blank 40 GiB second disk for VG `apps`) on the maintainer's Fedora workstation (`lab/kvm/lab.sh`). Each has a management NIC and a VIP NIC (`eth1`) on one private NAT subnet. The GitHub runner (`kvm-ushift-lab`, label `ushift-lab`) runs on the same workstation as a user service and starts at boot. CI runs only while the workstation is powered on.
- **Before (runs up to early Nov 2026):** two RHEL 9.8 VMs (4 vCPU, 16 GB) with a management NIC and a VIP NIC (`ens224`), plus a bastion VM for the runner. The bastion runner went offline. Compare results across the two labs by date and commit, not as one series.
- The repository is public since Dec 2026, and the dashboard is on [GitHub Pages](https://arthur-r-oliveira.github.io/1n1-microshift-ci/), served from the `gh-pages` branch. `lab/kvm/lab.sh dashboard` serves local KVM runs on the workstation.
- The lab blocks the public NTP pool, so an internal NTP server is configured.
- Nodes need access to the Red Hat CDN and registries, quay.io, GitHub (Argo CD) and PyPI (the PLC dependency).

## 7. Key design decisions

| # | Decision | Why |
|---|---|---|
| 1 | VIPs on a **dedicated NIC** with no address of its own, /32 with source policy routing; VRRP on the management NIC | MicroShift builds `br-ex` on the default-route NIC; keeps management traffic and VIP traffic apart; `track_interface` fails over on NIC loss |
| 2 | LVS `virtual_server` / `real_server` **off by default** | Not needed for VRRP failover. Measured: it delayed switch-over by about 1.5–4 s (likely source of the article's "~3 s") |
| 3 | keepalived applies config by **reload**, not restart | A restart with scripts in flight once made keepalived send SIGTERM to PID 1 (systemd re-exec, D-Bus dropped) |
| 4 | Application role comes **only from keepalived** (notify plus a 2 s re-send) | Asking the VIP "who is serving" from a pod is unreliable: OVN can answer locally, which made both nodes active |
| 5 | Single-writer: **the standby defers to the active**, two actives don't yield, and during catch-up the **higher epoch wins** | Journals converge after a node loss and after a split, even when the side that kept the VIP holds the lower epoch; discarded writes are reported, never silently dropped |
| 6 | **Read-only deploy key** for Argo CD (SSH) | Works for private and public repos; access is limited to this repository |
| 7 | **Fresh install per run** with an always-on teardown | Every run validates the full install path, not only an idempotent re-apply |
| 8 | **Chained `workflow_dispatch`** plus cron fallback | GitHub doesn't reliably fire frequent cron schedules |
| 9 | **Red Hat Hardened Images** (images.redhat.com, `registry.access.redhat.com/hi/`) for every workload: distroless runtimes, a builder variant for pip | Hardened, minimal, signed images with SBOMs; read-only root filesystems; no custom image build or registry needed |
| 10 | IPv6 disabled via **sysctl**, not the kernel argument | OVN-Kubernetes needs `/proc/sys/net/ipv6` |
| 11 | LVMS space by **dropping the `/home` LV** (`storage.yml`) | The root VG had no free space; homes move to `/var/home` |
| 12 | **Switchable replication mode**, alternated per run | Single-writer and islands are both valid designs with different trade-offs; testing both on the same lab shows each one's cost |
| 13 | Resource sampling from **cgroups via a transient unit**, no agent | Attributes usage to keepalived, MicroShift and each workload without installing anything that teardown would have to remove |
| 14 | The PLC **advertises the VIP** as its endpoint and listens on all addresses | Clients that read the endpoint from discovery get an address that survives a failover |
| 15 | **Workload partitioning** instead of systemd resource limits on MicroShift | Pinning keeps app pods off the platform CPUs without giving the kernel a reason to kill etcd |
| 16 | App PVCs in a **separate thin pool**, chosen by `storage.yml` and detected by `site.yml` | A full pool fails PVC writes only; the root filesystem (etcd, images, logs) is protected by ephemeral limits and `evictionHard` instead |
| 17 | `DOTNET_GCHeapHardLimit=0x40000000` (1 GiB, above the 384Mi limit) for the runaway app | With the GC's own cap at or below the container limit, the leak ends in an in-process `OutOfMemoryException` or an abort, not the kernel's OOM kill that T25a checks (FAILURES.md #31) |

## 8. References

Keys in brackets (e.g. [DS4 §Fault tolerance]) refer to [REFERENCES.md](REFERENCES.md), which also holds the glossary: industrial edge, PLC, SCADA/MES, OPC UA, ServiceLevel, VRRP, epoch, split brain, islands, version vector, G-counter, last write wins, RTO/RPO.
