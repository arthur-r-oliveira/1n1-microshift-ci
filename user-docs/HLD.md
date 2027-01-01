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
| Status exposed | `/stats` | `ServiceLevel` (255 Healthy/active; standby 200 Healthy in islands mode, where it takes writes, 100 Degraded in single-writer mode; 1 NoData/catching up [OPCUA-P4-SL]), `RedundancySupport` Hot, `ServerUriArray`, `Peer.*` nodes |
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

The control-plane view held in all five runs: API `/readyz` was 100% available on both nodes (polled every 200 ms), the PLC's longest gap was 0.2 s, there was no VRRP state change, and MicroShift and etcd never restarted. Runs 2 and 3 used uncommitted fixes; `lab/kvm/lab.yml -t test` now marks such runs `+dirty` in their ref.

### 4.8 Client-side failover next to the VIP (T26)

The VIP path waits for keepalived: after a node loss, the 3.61 s VRRP master-down interval plus the PLC's promotion. Some plants can't wait that long. The same deployment therefore also serves a second path: each island has its own OPC-UA client (SCADA/HMI) that knows **both** nodes' addresses, bypasses keepalived, detects the failure itself and writes to the surviving node. This is OPC UA **non-transparent server redundancy** [OPCUA-P4-6.6]: the servers expose `ServerRedundancy` (`RedundancySupport`, `ServerUriArray`) and `ServiceLevel`; the client keeps a session and a subscription on every server ("Hot") and uses the one with the highest ServiceLevel.

| | VIP path (T18–T24) | Direct path (T26) |
|---|---|---|
| Client knows | the VIP | both nodes' island addresses |
| Who detects a failure | keepalived (health check, VRRP adverts) | the client: no heartbeat for 0.3 s, or a write that times out or is refused |
| Writes go to | the VRRP MASTER | the reachable server with the highest ServiceLevel; a tie goes to the own island's node |
| Node loss costs at least | 3.61 s (master-down interval) | the client's detection plus one write |
| Needs | nothing on the client | islands mode (active-active writes), a client that implements the switch |

Both paths run against the same PLC pods at the same time, and T26 measures them on the same events.

**Active-active writes.** In islands mode a STANDBY accepts writes too, so the survivor takes them at once, without a promotion. The rules for diverged histories are those of section 4.4: union merge, G-counter, last-write-wins setpoint with conflicts logged. VIP clients only reach the MASTER, so nothing changes for them. In single-writer mode a STANDBY stays read-only (ServiceLevel 100), and a direct client can only wait for keepalived: T26 then reports for comparison, without gating.

**One writer while clients see both nodes.** The MASTER reports 255 and the STANDBY 200, so every client that can reach the MASTER writes there; keepalived stays the tiebreaker. Histories diverge only when a client can reach just the other node, which is an island split.

| ServiceLevel | Meaning (Part 4 subrange) | Client |
|---|---|---|
| 255 | ACTIVE, Healthy | preferred |
| 200 | STANDBY in islands mode, Healthy (takes writes) | used if the MASTER is unreachable |
| 100 | STANDBY in single-writer mode, Degraded (read-only) | writes refused |
| 1 | catching up after a start or promotion, NoData | not used |

**Near-zero RPO.** A write is replicated synchronously to the peer within 0.1 s when a peer session is open; otherwise it is acknowledged locally (availability first) and anti-entropy sends it later. Writes acknowledged by a node that is then lost stay on that node until it returns, and are merged then: T26 checks that none is lost after the merge.

**Lab topology.** Separate networks make the cuts real (KVM lab, `lab/kvm/lab.yml` tags `up` and `clients`; details in [LLD §9](LLD.md#9-lab-networks-kvm-lab-labkvmlabyml)):

| Network | Members | Carries |
|---|---|---|
| management (NAT) | both nodes, runner, client VMs | SSH, VRRP, VIP clients |
| replication (isolated) | both nodes | PLC and store replication |
| island A (isolated) | both nodes, client A | island A's client |
| island B (isolated) | both nodes, client B | island B's client |

Client and replication paths are cut for real (`virsh domif-setlink` on the runner host). Node loss cuts Node 01's replication and island links, and isolates its VRRP and VIP NIC exactly as T20 does (VRRP dropped before the VIP NIC goes down; otherwise keepalived's FAULT advert reaches Node 02 over the management NIC and the takeover is a planned one). Management stays up for the runner. A frozen VM (`virsh suspend`) was tried first: it comes back with a stale clock, and stepping the clock restarts MicroShift, which moves the VIP ([FAILURES.md #38](FAILURES.md)). An island split cuts replication and both cross links (Node 01 on island B, Node 02 on island A); VRRP on the management network is untouched, so keepalived doesn't split, and island B's writes are taken by Node 02 as STANDBY.

```mermaid
sequenceDiagram
  autonumber
  participant A as Island A client
  participant N1 as Node 01 (MASTER, 255)
  participant N2 as Node 02 (STANDBY, 200)
  A->>N1: WriteSetpoint (sessions open on both nodes)
  N1->>N2: Replicate (≤ 0.1 s, then ack)
  Note over N1: node lost (links cut)
  A--xN1: no heartbeat for 0.3 s: abort the write in flight
  A->>N2: same write id
  N2-->>A: ack (STANDBY takes writes in islands mode)
  Note over N1,N2: Node 01 back: catch-up (ServiceLevel 1), merge, then 255
  A->>N1: back to its own node
```

**What the standard doesn't cover.** OPC UA assumes the servers of a redundant set keep their data in step and doesn't say how, or what happens when they can't talk. Accepting writes on both sides and merging later is this application's choice. Sessions and subscriptions aren't mirrored between the servers (that would be HotAndMirrored or Transparent), so the client holds its own session on each one. See [REFERENCES](REFERENCES.md#conformance-note-opc-ua-redundancy).

**Evidence.** The localhost tests (`tests/test_direct_local.py`) check the logic in every lint run. Timing comes only from T26 on the lab; no finding is drawn from it until enough runs exist in both modes. First local KVM runs (3, islands mode, 20 Dec 2026, uncommitted branch `direct-client-failover`; unconfirmed):

| Event | Direct client, longest write gap | VIP client, same event |
|---|---|---|
| Node 01 loss (T26a, silent: no priority-0 advert) | island A 0.30–0.39 s, island B 0.21–0.22 s | RTO 2.9 and 3.6 s; one run 9.7 s, not explained yet (T20's published maximum is 4.8 s) |
| Node 01 back (T26b) | island A 0.15–0.21 s | n/a |
| Replication cut only (T26c) | every write on Node 01: one writer, 0 conflicts | n/a |
| Island split, 30 s (T26d) | island B 0.56–0.60 s; ~330 conflicts logged, last write wins | n/a |

0 acknowledged writes lost per writer in every run. The first runs on the lab exposed four lab and runner defects, fixed before these numbers ([FAILURES.md #38](FAILURES.md)).

### 4.9 PRP between the nodes (T27)

The article puts VRRP on the management NIC. One switch or cable between the two nodes is then a single point of failure for VRRP: losing it is the split brain of T24. PRP (Parallel Redundancy Protocol, IEC 62439-3) is the plant-network answer. Each node joins two independent LANs, sends every frame on both, and the receiver keeps the first copy. Losing one LAN costs no frame and no time.

Role `prp` builds `prp0` on each node on every run, unless `PRP_ENABLED=false` or the lab lacks the two NICs. It is a kernel `hsr` device in PRP mode over two NICs on the lab networks `prpa` and `prpb`, declared in the nmstate state file `/etc/nmstate/30-prp.yml` (type `hsr`, `protocol: prp`) and applied by `nmstate.service`, with no gateway, so MicroShift keeps `br-ex` on the management NIC. This is the side-network layout that passed on Single Node OpenShift in [PRP-OCP]. Putting `prp0` under `br-ex` is blocked there and not tried here.

**The article's paths stay as they are.** If the VIP instances and replication moved onto `prp0`, every other result (T05/T06, T18–T26) would describe a layout the article doesn't have. Instead, `prp0` carries T27's own traffic:

| Traffic on `prp0` | What it stands for |
|---|---|
| Shadow keepalived instance `VI_PRP` (VRID 60, `advert_int 1`, priority 100/99, unicast, a VIP at `.10` of `PRP_NET`, no health check) | VRRP between the nodes, with the same timers as the VIP instances. It changes state only when adverts over the PRP pair stop |
| 100/s ping from Node 01 to Node 02 (reply timeout 1 s) | Any traffic between the nodes, such as replication |

`VI_PRP` has no `notify` hooks and its VIP isn't used by any client. `journal()` in `run_tests.py` drops its lines, so the other tests read the VIP instances only.

**What T27 checks.**
- **One LAN cut (T27a: LAN A, T27b: LAN B).** `virsh domif-setlink` on both nodes, 20 s. To pass:
  - `VI_PRP` changes state on neither node;
  - 0 pings lost, 0 duplicates (a duplicate means the receiver failed to drop the second copy);
  - the cut is proven: the cut port's receive counter stops while the other one keeps counting. Zero loss alone proves nothing, because a cut that never happened also loses nothing ([PRP-OCP] found this with a no-op cut).
- **Both LANs cut (T27c).** A control: `VI_PRP` must change state on both nodes, and Node 01 must be master again after the heal. Without it, the silence in T27a/b could mean the instance doesn't react at all. `virsh domif-setlink` drops carrier on the nodes' own ports. With both down, `prp0` itself goes down, and keepalived puts `VI_PRP` into FAULT on both nodes: no MASTER anywhere, an outage rather than a split (first local run, 1 Jan 2027; unconfirmed). A MASTER/MASTER split needs carrier to stay up, such as a switch failing further away, which this cut can't produce. T27c reports which of the two happened.

**Scope.** PRP protects the path, not the nodes. T27 shows what PRP would give the article's VRRP, not a measurement of the VIP instances themselves. Leave T27 out with the `prp` group (`run_tests.py --skip prp`, or the repo variable `SKIP_TEST_GROUPS=prp`). Leave `prp0` out entirely with `PRP_ENABLED=false`.

On RHEL 9.8 (kernel 5.14.0-687.5.3.el9_8) `hsr.ko` ships in `kernel-modules-core`, a base package, so image-mode builds need nothing extra. NetworkManager 1.54.3 has the `hsr` connection type (checked on the KVM lab, 1 Jan 2027); nmstate declares `hsr` with `protocol: prp` from 2.2.59, and RHEL 9.8 ships 2.2.64. If `hsr` doesn't load on another build, role `prp` installs `kernel-modules-extra` (package mode). Each run records the providing package in `environment.hsr_module`. No runs yet, so no finding until there are.

## 5. Non-functional design

- **Repeatability:** a fresh install per run, a pinned controller toolchain (`tools/ci_setup.py`), pinned collections, and pinned image tags for the workloads.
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

- **Since 19 Nov 2026 (the KVM lab):** two RHEL 9.8 VMs (4 vCPU, 16 GiB, 120 GiB root, a blank 40 GiB second disk for VG `apps`) on the maintainer's Fedora workstation (`lab/kvm/lab.yml`). Each has a management NIC and a VIP NIC (`eth1`) on one private NAT subnet. Since Dec 2026 also three isolated networks (replication, island A, island B) and two small island client VMs (1 vCPU, 1.5 GiB) for T26 (section 4.8), and two more isolated networks, PRP LAN A and B, for T27 (section 4.9). The GitHub runner (`kvm-ushift-lab`, label `ushift-lab`) runs on the same workstation as a user service and starts at boot. CI runs only while the workstation is powered on.
- **Before (runs up to early Nov 2026):** two RHEL 9.8 VMs (4 vCPU, 16 GB) with a management NIC and a VIP NIC (`ens224`), plus a bastion VM for the runner. The bastion runner went offline. Compare results across the two labs by date and commit, not as one series.
- The repository is public since Dec 2026, and the dashboard is on [GitHub Pages](https://arthur-r-oliveira.github.io/1n1-microshift-ci/), served from the `gh-pages` branch. Local KVM runs go to `site-kvm/` on the workstation, served on `127.0.0.1` only.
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
| 18 | **Active-active writes in islands mode**, with ServiceLevel 255 MASTER / 200 STANDBY | Direct clients (T26) switch to the survivor without waiting for keepalived, while clients that see both nodes still agree on one writer; VIP clients are unaffected |
| 19 | **Real link cuts** on separate lab networks (`virsh domif-setlink`) for T26 | A cut that keeps the client↔survivor path while removing replication can't be expressed with one shared network; real cuts are silent, like a failed link |
| 20 | **PRP on every run, with its own traffic** (`prp0` as a side network: a shadow VRRP instance and a ping stream); the VIP instances and replication stay on the article's paths | T27 runs by default without changing what the other tests measure. A side network because `prp0` under `br-ex` is blocked on OpenShift [PRP-OCP] |

## 8. References

Keys in brackets (e.g. [DS4 §Fault tolerance]) refer to [REFERENCES.md](REFERENCES.md), which also holds the glossary: industrial edge, PLC, SCADA/MES, OPC UA, ServiceLevel, VRRP, epoch, split brain, islands, version vector, G-counter, last write wins, RTO/RPO.
