# High-level design

## 1. Purpose and scope

[KCS 7127121](https://access.redhat.com/solutions/7127121) explains how to get redundancy from two Red Hat build of MicroShift nodes: MicroShift doesn't cluster, so two independent instances sit behind a Keepalived virtual IP (VIP) on the RHEL base OS. A GitOps agent keeps them consistent, and stateful applications replicate their own data.

This project checks that guidance **continuously on real hardware**:
- it installs the pattern from scratch;
- it injects failures (planned failover/failback, maintenance, node loss, link cuts);
- it measures what clients see;
- it publishes the results.

That turns the article's statements ("~3 seconds of failover", "transparent failback", "the application's responsibility") into numbers that are re-checked on every run.

**In scope:**
- the 1+1 pattern on RHEL 9 with MicroShift 4.22, keepalived from RHEL AppStream, and microshift-gitops;
- three workloads: stateless, a replicated store, and a simulated OPC-UA PLC;
- the client-side measurements;
- reporting (dashboard, JUnit, logs).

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
  subgraph bastion["Bastion VM"]
    runner["Actions runner<br/>Ansible · run_tests.py"]
    clients["Clients<br/>probe.py · store_client.py · opcua_client.py"]
  end
  vip(("VIP1<br/>(dedicated NIC)"))
  subgraph n1["Node 01 · priority 100"]
    ka1["keepalived"]
    w1["failover-probe · replicated-store · opcua-plc"]
    pv1[("LVMS PVCs")]
  end
  subgraph n2["Node 02 · priority 99"]
    ka2["keepalived"]
    w2["failover-probe · replicated-store · opcua-plc"]
    pv2[("LVMS PVCs")]
  end
  clients --> vip
  vip == "MASTER" ==> w1
  vip -. "after failover" .-> w2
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
| **Dashboard** (`dashboard/`) | Static site: a cross-run overview and per-run deep dive. Published to `gh-pages`, the lab httpd and an artifact. |
| **CI workflow** | lint → deploy (fresh install) → test → publish → teardown → queue the next run |

## 4. Main flows

### 4.1 One CI run

```mermaid
flowchart LR
  t["dispatch · push · cron"] --> lint --> deploy["deploy<br/>fresh install"] --> test["test<br/>T01–T21"] --> publish --> teardown["teardown<br/>(always)"] --> next["next<br/>queue the next run"]
```

Each run installs everything from scratch and removes it at the end, so every run proves a clean install. Runs are serialized by a concurrency group. The `next` job keeps them coming back to back, about 4 per hour.

### 4.2 Failover and failback (VRRP)

VRRP elects the master by priority [RFC3768] (keepalived defaults to VRRPv2; current VRRPv3 is [RFC9568]).

1. MicroShift stops on Node 01. Within ≤ 2 s the health check fails, Node 01 enters FAULT and sends a priority-0 advertisement.
2. Node 02 becomes MASTER, adds the VIP and sends gratuitous ARPs [RFC5227]. Clients reconnect to Node 02.
3. When MicroShift is back on Node 01, the check passes and Node 01 preempts (priority 100). The VIP returns to it.

### 4.3 Application-level replication

Both stateful workloads use **primary-backup replication** [DS4 §Consistency and replication]. The **active** instance (behind the VIP) persists every write to its PVC, replicates it to the peer synchronously (with a short budget), and re-sends anything unacknowledged in the background. An instance that **becomes active** first catches up from its peer. When journals diverge after a node loss, the **higher epoch wins** [DS4 §Fault tolerance], [RAFT]: the loser discards its unreplicated tail, and that discard is reported as RPO. Writes keep being accepted while the peer is unreachable (availability over consistency during a partition [CAP]).

| | replicated-store | opcua-plc |
|---|---|---|
| Protocol to the client | HTTP (NodePort 30500) | OPC-UA (NodePort 30484): subscriptions plus the `WriteSetpoint` method |
| Replication between instances | HTTP `POST /replicate`, `GET /records` | OPC-UA method calls `Replicate`, `GetJournal` |
| Status exposed | `/stats` | `ServiceLevel` (255 Healthy/active, 100 Degraded/standby, 1 NoData/catching up [OPCUA-P4-SL]), `Peer.*` nodes |
| Role source | keepalived notify and sync hooks | keepalived notify and sync hooks (port 30485) |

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
  - fork PRs are ignored;
  - Argo CD gets read-only access through a deploy key;
  - workloads run non-root, with dropped capabilities, seccomp and a read-only root filesystem.
- **Availability of results:** every run publishes, including failed ones. The dashboard keeps 500 runs; artifacts are kept for 30 days.

## 6. Environment and constraints

- Two RHEL 9.8 VMs (4 vCPU, 16 GB), each with a management NIC and a dedicated VIP NIC on the same subnet; one bastion VM (RHEL 9) for the runner.
- The repository is **private** for now, so GitHub Pages isn't available. The dashboard is served from the bastion on the lab network, and uploaded as an artifact on every run.
- The lab blocks the public NTP pool, so an internal NTP server is configured.
- Nodes need access to the Red Hat CDN and registries, quay.io, GitHub (Argo CD) and PyPI (the PLC dependency).

## 7. Key design decisions

| # | Decision | Why |
|---|---|---|
| 1 | VIPs on a **dedicated NIC** with no address of its own, /32 with source policy routing; VRRP on the management NIC | MicroShift builds `br-ex` on the default-route NIC; keeps management traffic and VIP traffic apart; `track_interface` fails over on NIC loss |
| 2 | LVS `virtual_server` / `real_server` **off by default** | Not needed for VRRP failover. Measured: it delayed switch-over by about 1.5–4 s (likely source of the article's "~3 s") |
| 3 | keepalived applies config by **reload**, not restart | A restart with scripts in flight once made keepalived send SIGTERM to PID 1 (systemd re-exec, D-Bus dropped) |
| 4 | Application role comes **only from keepalived** (notify plus a 2 s re-send) | Asking the VIP "who is serving" from a pod is unreliable: OVN can answer locally, which made both nodes active |
| 5 | **Higher epoch wins** on journal divergence | Journals converge after a node loss; discarded writes are reported, never silently merged |
| 6 | **Read-only deploy key** for Argo CD (SSH) | Works for private and public repos; access is limited to this repository |
| 7 | **Fresh install per run** with an always-on teardown | Every run validates the full install path, not only an idempotent re-apply |
| 8 | **Chained `workflow_dispatch`** plus cron fallback | GitHub doesn't reliably fire frequent cron schedules |
| 9 | **Red Hat Hardened Images** (images.redhat.com, `registry.access.redhat.com/hi/`) for every workload: distroless runtimes, a builder variant for pip | Hardened, minimal, signed images with SBOMs; read-only root filesystems; no custom image build or registry needed |
| 10 | IPv6 disabled via **sysctl**, not the kernel argument | OVN-Kubernetes needs `/proc/sys/net/ipv6` |
| 11 | LVMS space by **dropping the `/home` LV** (`storage.yml`) | The root VG had no free space; homes move to `/var/home` |

## 8. References

Keys in brackets (e.g. [DS4 §Fault tolerance]) refer to [REFERENCES.md](REFERENCES.md), which also holds the glossary: industrial edge, PLC, SCADA/MES, OPC UA, ServiceLevel, VRRP, epoch, RTO/RPO.
