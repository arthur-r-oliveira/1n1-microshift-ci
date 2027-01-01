# 1+1 MicroShift failover CI

[![Validate](https://github.com/arthur-r-oliveira/1n1-microshift-ci/actions/workflows/validate.yml/badge.svg?branch=main)](https://github.com/arthur-r-oliveira/1n1-microshift-ci/actions/workflows/validate.yml)
[![KCS 7127121](https://img.shields.io/badge/guidance-KCS%207127121-cc0000)](https://access.redhat.com/solutions/7127121)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Lab pass rate](https://img.shields.io/endpoint?url=https://arthur-r-oliveira.github.io/1n1-microshift-ci/data/badges/pass-rate.json)](https://arthur-r-oliveira.github.io/1n1-microshift-ci/)
[![Last lab run](https://img.shields.io/endpoint?url=https://arthur-r-oliveira.github.io/1n1-microshift-ci/data/badges/last-run.json)](https://arthur-r-oliveira.github.io/1n1-microshift-ci/)
[![Planned failover](https://img.shields.io/endpoint?url=https://arthur-r-oliveira.github.io/1n1-microshift-ci/data/badges/failover.json)](https://arthur-r-oliveira.github.io/1n1-microshift-ci/)

## Why

Customers running Red Hat build of MicroShift at the edge often ask how to get redundancy from two small devices. MicroShift doesn't cluster, so the answer in [KCS 7127121 — How to achieve Redundancy and implement a 1+1 Keepalived Failover with MicroShift?](https://access.redhat.com/solutions/7127121) is a 1+1 pattern: two independent MicroShift nodes behind an OS-level Keepalived VIP.

This repository turns that guidance into a pipeline that runs on real hardware. It deploys the pattern from scratch, checks each statement in the article against what actually happens, and publishes the measurements. That lets the article's numbers and steps be re-verified on every MicroShift and RHEL release.

The guidance under test is [KCS 7127121](https://access.redhat.com/solutions/7127121). A local, uncommitted copy of the article (`docs/1n1-blueprint.md`, gitignored) is used only by the link check (T11).

## Documentation

- [High-level design (HLD)](user-docs/HLD.md): purpose, architecture, flows, design decisions.
- [Low-level design (LLD)](user-docs/LLD.md): roles, configuration, workloads, tests, reports, CI.
- [Operations runbook](user-docs/OPERATIONS.md): running, pausing, secrets, runner, troubleshooting.
- [Failures observed](user-docs/FAILURES.md): every failure seen so far, its root cause, the fix and the test that guards it.
- [Glossary and references](user-docs/REFERENCES.md): OPC UA, PLC, industrial edge, VRRP, replication, RTO/RPO, with public sources (Tanenbaum & van Steen, OPC Foundation, IETF, NIST).

## TL;DR of the guidance ([KCS 7127121](https://access.redhat.com/solutions/7127121))

- **MicroShift does not natively cluster**: no multi-node clusters, no clustered etcd. For true HA at the edge, use OpenShift's 3-node, Two-Node with Arbiter (TNA) or Two-Node with Fencing (TNF) topologies. These need server-class nodes, and TNF also needs BMCs.
- **1+1 failover with Keepalived** on the RHEL base OS is a supported configuration, as long as every component, especially Keepalived, comes from the Red Hat distribution.
  - Node 01 is the primary (priority 100) and Node 02 the backup (99). They share a virtual IP that clients use.
  - A `vrrp_script` (`MicroShift_keepalived_check`) health-checks MicroShift every 2 s. When it fails, Node 01 enters FAULT and drops the VIP. Node 02 takes the VIP over and sends gratuitous ARPs.
  - Clients see **about 3 s of failover** for a simple web service or NodePort. Service switches back automatically when MicroShift recovers on Node 01.
  - Restarting MicroShift (upgrades, config changes) fails the check, so never do maintenance on both nodes at once.
- **A GitOps agent** on each node keeps applications consistent across the two independent instances.
- **Stateful apps replicate their own data**: there is no shared storage and etcd isn't replicated. For stateless apps, use multiple replicas spread across the nodes, behind Keepalived or HAProxy.

## Architecture

```mermaid
flowchart TB
  gh["GitHub<br/>repo · Actions · Pages dashboard"]

  subgraph bastion["Runner host · lab network"]
    direction LR
    runner["Actions runner<br/>Ansible · run_tests.py"]
    clients["Clients via the VIP<br/>probe.py · store_client.py · opcua_client.py"]
    seg["Segment clients (split brain)<br/>A → Node 01 · B → Node 02"]
  end

  vip(("VIP1<br/>ens224"))

  subgraph n1["Node 01 · MicroShift 4.22 · priority 100"]
    direction TB
    ka1["keepalived<br/>MicroShift_keepalived_check"]
    app1["failover-probe<br/>:80 · :30080 · :30400"]
    st1["replicated-store<br/>:30500"]
    plc1["opcua-plc<br/>:30484 · role :30485"]
    pvc1[("LVMS PVCs")]
    argo1["Argo CD"]
    smp1["node_sampler<br/>cgroups · /proc"]
    st1 --- pvc1
    plc1 --- pvc1
  end

  subgraph n2["Node 02 · MicroShift 4.22 · priority 99"]
    direction TB
    ka2["keepalived<br/>MicroShift_keepalived_check"]
    app2["failover-probe<br/>:80 · :30080 · :30400"]
    st2["replicated-store<br/>:30500"]
    plc2["opcua-plc<br/>:30484 · role :30485"]
    pvc2[("LVMS PVCs")]
    argo2["Argo CD"]
    smp2["node_sampler<br/>cgroups · /proc"]
    st2 --- pvc2
    plc2 --- pvc2
  end

  gh <-- "jobs · results" --> runner
  runner -. "Ansible over SSH: deploy · teardown" .-> n1 & n2
  clients --> vip
  seg -. "node IPs" .-> n1 & n2
  vip == "MASTER holds the VIP" ==> n1
  vip -. "after failover" .-> n2
  ka1 <-- "VRRP · mgmt NIC" --> ka2
  st1 <-- "replication + catch-up (HTTP)" --> st2
  plc1 <-- "replication (OPC-UA)" --> plc2
  argo1 & argo2 -. "pull apps/" .-> gh
```

## What the pipeline does

1. **Deploy**: Ansible installs MicroShift 4.22 with LVMS, Keepalived (RHEL AppStream), microshift-gitops, a probe app and the replicated store on two RHEL 9.8 nodes.
2. **Test**: `tools/run_tests.py` checks each claim, measures client-perceived failover through the VIP, verifies that no acknowledged write is lost across a planned failover and failback, splits the nodes apart (split brain), and records application metrics (write latency, replication lag and round trip) and the resources each layer uses.
3. **Publish**: results go to the [GitHub Pages dashboard](https://arthur-r-oliveira.github.io/1n1-microshift-ci/) (`gh-pages` branch). Its first tab, **Why it matters**, is for product and field teams: headline results, three animations (a replay of a real VIP failover, a schematic of direct OPC UA clients switching nodes, and a replay of replication, failback catch-up and split brain in both modes), who benefits, the hardware footprint compared with the OpenShift two-node and three-node topologies, and the trade-offs. The **CI results** and **Run details** tabs carry claim traceability, a failover trend, per-request timelines, keepalived/probe logs, results per replication mode, application metrics, resource usage per layer and review notes on the guidance.
4. **Teardown**: MicroShift, LVMS volumes, GitOps and keepalived are removed after every run (even failed ones), so each run proves a fresh install. One-time host preparation and, by default, the image cache are kept. Dispatch inputs `teardown_before` / `teardown_after` override this.

## CI pipeline

```mermaid
flowchart LR
  trig["weekly, Mon 16:30 Lisbon (+extras)<br/>push to main · manual dispatch"] --> lint
  lint["lint<br/>secret scan · yamllint · ansible-lint<br/>unit tests (pytest)"] --> deploy
  deploy["deploy<br/>fresh install: VIP NIC, MicroShift + LVMS,<br/>keepalived, GitOps, workloads<br/>replication mode: odd run single-writer, even islands"] --> test
  test["test<br/>T01–T25 against the live pair<br/>+ resource sampling on both nodes"] --> publish
  publish["publish<br/>redacted results → Pages dashboard"] --> teardown
  teardown["teardown (always)<br/>remove MicroShift, LVMS LVs, keepalived"] --> next
  next["next<br/>queue the next run"]
```

## Stateful use case: the application replicates its own data

The KCS states that for stateful apps, replication and failover are the application's responsibility. To test that, the pipeline runs a small **replicated store** (`apps/replicated-store/`), one instance per node:
- **Data:** an append-only log on an **LVMS PVC**, fsync'd per write. Writes are idempotent on the client's record id.
- **Replication:** the ACTIVE instance (behind the VIP) replicates every write to its peer synchronously (300 ms budget) and keeps a background replicator for anything not yet acknowledged.
- **Role:** keepalived is the only source. Its `notify_master/backup/fault` hooks push each instance its VRRP state. A `vrrp_script` (`app_role_sync`, always exits 0) re-sends the state every 2 s, which covers pod restarts and missed hooks. Asking the VIP "who is serving" from inside the cluster is deliberately not used: OVN-Kubernetes can answer a pod's request to the VIP locally, which made both nodes believe they were active in testing.
- **Promotion:** an instance that becomes ACTIVE bumps its epoch and **catches up from its peer before accepting writes**. Meanwhile writes get 503 and the client retries. If the peer is down, catch-up gives up within about 1 s so the failover isn't held up.
- **Availability first:** when the peer is unreachable, writes are still acknowledged and replicated once it's back. The price: a write acknowledged while the peer was unreachable is lost if the active node then fails for good, and in single-writer mode such writes are discarded (and reported) after a split. "No acknowledged write lost" (T14, T15) holds for planned failover, where Node 01's pods keep running.
- **Split brain** (both nodes accepted writes): `REPLICATION_MODE` decides. **single-writer**: the standby defers to the current active, and the other side's records are discarded and reported. **islands**: records are numbered per origin and merged by version vector, so nothing is lost. See [Islands and split brain](user-docs/HLD.md#44-islands-and-split-brain).

```mermaid
sequenceDiagram
  autonumber
  participant C as Client (bastion)
  participant V as VIP1
  participant A as Store on Node 01
  participant B as Store on Node 02
  C->>V: POST /records (id, value)
  V->>A: (Node 01 is MASTER)
  A->>A: append + fsync (seq n, epoch e)
  A->>B: replicate seq n
  B-->>A: ack
  A-->>C: 200 seq n, replicated
  Note over A: systemctl stop microshift → check fails → FAULT
  A->>A: notify_fault → STANDBY
  Note over B: VRRP: Node 02 → MASTER, VIP moves
  B->>B: notify_master → ACTIVE, epoch e+1, catch up from A
  C->>V: POST /records (retries same id)
  V->>B: forwarded (Node 02 now MASTER)
  B->>A: replicate (A's pods still run)
  B-->>C: 200 seq n+1
  Note over A: MicroShift back → check passes → MASTER again (priority 100)
  A->>A: notify_master → ACTIVE, epoch e+2
  A->>B: catch up: GET /records?since=…
  C->>V: POST /records
  V->>A: forwarded (Node 01 MASTER again)
  A-->>C: 503 while catching up (client retries)
  A-->>C: 200 once caught up
```

**How it relates to OPC-UA:** the VIP gives clients one endpoint and the data is mirrored between the servers (hot standby). That is **not** OPC UA *transparent* redundancy in the specification's sense (OPC 10000-4 §6.6.2): sessions and subscriptions aren't mirrored, so clients reconnect and retry, which is what the store and OPC-UA clients do. See the conformance note in [user-docs/REFERENCES.md](user-docs/REFERENCES.md).

## OPC-UA use case: simulated PLC with server-to-server replication

`apps/opcua-plc/` runs a simulated PLC on each node (Python `asyncua` 2.1.0 on **Red Hat Hardened Images** ([images.redhat.com](https://images.redhat.com/), pulled from `registry.access.redhat.com/hi/`): the `hi/python:3.15-builder` init container installs the pinned library, the distroless `hi/python:3.15` runtime runs it with a read-only root filesystem). The active PLC runs the process (a production counter at 10 Hz) and accepts setpoints through the `WriteSetpoint` OPC-UA method. **All replication between the two PLCs uses OPC-UA:**
- **Data:** the active PLC calls `Replicate(...)` on its peer every 100 ms (state) and synchronously for each acknowledged setpoint (journal entry). Both are persisted on each node's LVMS PVC.
- **Status:** each server publishes its role and the standard **ServiceLevel** (255 active; standby 200 in islands mode, 100 in single-writer mode; 1 catching up), `RedundancySupport` Hot and `ServerUriArray`, plus the peer's status learned over the link (`Peer.Role`, `Peer.ServiceLevel`, `Peer.LastSync`).
- **Catch-up and conflicts:** a PLC becoming active first calls `GetJournal(since)` on its peer. In **single-writer** mode, if the journals diverged, a standby defers to the active; while both are active (just after a split heals) neither yields until VRRP demotes one; during catch-up the **higher epoch wins**. The loser discards its unreplicated tail and reports its own acknowledged writes among them, once each. In **islands** mode both PLCs merge: every setpoint write is kept, the production counter adds up both islands (G-counter), and the setpoint is last-write-wins with conflicts logged (`Status/SetpointConflicts`).
- **Endpoint:** the server advertises the VIP (`OPCUA_ENDPOINT`) rather than `0.0.0.0`, so discovery hands clients an address that survives a failover.
- **Role** comes from keepalived (the notify/sync hooks also call the PLC on port 30485).
- **Two client paths, one deployment:** VIP clients follow keepalived (T18–T24). **Direct clients** (T26), one per island, know both nodes and switch to the survivor themselves, without waiting for VRRP: OPC UA non-transparent redundancy. In islands mode a STANDBY takes writes too (active-active), so the survivor answers at once; while a client sees both nodes it writes to the MASTER (ServiceLevel 255 over 200). Design in [HLD §4.8](user-docs/HLD.md#48-client-side-failover-next-to-the-vip-t26).

`tools/opcua_client.py` acts as SCADA/MES on the runner host: a 100 ms subscription through the VIP, a setpoint write every second, automatic reconnect. It measures, per scenario:
- **RTO:** fault → first data from the new server;
- **outage:** last data from the old server → first data from the new one;
- **session recovery:** time to re-establish the OPC-UA session;
- **RPO:** counter increments and acknowledged writes lost.

OPC-UA sessions are long-lived, so RTO includes noticing the broken session and reconnecting (the gate is 10 s, `OPCUA_RTO_LIMIT_S`; 1.6–3.6 s over 120 CI runs; local lab runs once reached about 6 s when the old PLC kept serving its open sessions, see [FAILURES.md #1](user-docs/FAILURES.md)). Limits: security mode None, simulated process values, sessions aren't migrated (clients reconnect, as with any transparent-redundancy setup behind a VIP).

## Layout

| Path | What |
|---|---|
| `ansible/site.yml` | Roles: `vip_nic`, `microshift`, `keepalived`, `gitops`, `app` |
| `ansible/storage.yml` | One-time host preparation for LVMS: a thin pool for app PVCs, as VG `apps` on a second disk (`STORAGE_APPS_DISK`) or carved from VG `rhel` after moving `/home` to `/var/home` |
| `ansible/teardown.yml` | Removes the MicroShift stack (data, LVMS LVs, packages, keepalived, configs); runs at the end of every CI run |
| `apps/failover-probe/` | nginx (`hi/nginx:1.30`) + Python TCP responder (`hi/python:3.15`) that answer `node=<name>`, exposed as Route :80, NodePort 30080 (HTTP) and 30400 (TCP). Synced by Argo CD on each node. |
| `apps/opcua-plc/` | Simulated OPC-UA PLC (`src/plc.py`) on Red Hat Hardened Images, LVMS PVC, NodePorts 30484 (OPC-UA) and 30485 (role hook). Synced by Argo CD. |
| `apps/replicated-store/` | Stateful use case: replicated record store (`src/server.py`, stdlib Python on `hi/python:3.15`) with an LVMS PVC, NodePort 30500. Synced by Argo CD; per-node peer settings come from Ansible. |
| `tools/probe.py` | Client prober: one request per target every 100 ms, timestamped at send time |
| `tools/opcua_client.py` | OPC-UA client: subscription, setpoint writes, reconnect; RTO/RPO metrics and journal verification |
| `tools/store_client.py` | Store client: steady writes through the VIP with retries, verification of both nodes |
| `tools/run_tests.py` | Test runner. Writes redacted `results/results.json`, `results/junit.xml`, the job summary and evidence. |
| `tools/app_metrics.py` | Polls the store and PLC status on both nodes during the tests; series and percentiles together with the clients' latencies |
| `tools/node_sampler.py`, `tools/resources.py` | Resource sampler run on each node during the tests (cgroups, `/proc`), and its runner-side collection and summaries |
| `tests/` | Unit tests (pytest): replication rules and a localhost split brain in both modes; run in the lint job |
| `tools/publish.py` | Adds a run to the Pages site |
| `tools/offline_dashboard.py` | Single-file offline copy of the dashboard, to attach to Slack or Jira |
| `tools/findings.json` | Review notes on the guidance, shown on the dashboard |
| `dashboard/` | Static dashboard (no external dependencies) |

## Tests

| ID | Claim | How |
|---|---|---|
| T01 | Keepalived from the Red Hat distribution | rpm vendor + source repo |
| T02 | MicroShift does not cluster | one node per instance |
| T03 | Primary 100, backup 99, 2 s `MicroShift_keepalived_check`, VIP on Node 01 | rendered config + VIP holder |
| T04 | Failing check → FAULT | journal timing after `systemctl stop microshift`; the FAULT must follow the check script's failure |
| T05/T06 | ~3 s failover for web (Route) and NodePort/TCP | time until Node 02 answers through the VIP, threshold 4 s; client downtime reported (Node 01's pods keep serving during a planned stop) |
| T07 | Backup takes the VIP, sends gratuitous ARP | journal + tcpdump on Node 02 |
| T08 | Transparent failback | start MicroShift on Node 01, measure |
| T09 | GitOps keeps nodes consistent | Argo CD Synced/Healthy at the same revision; self-heal after drift |
| T10 | Maintenance on both nodes = outage | simultaneous restart |
| T11 | Links in KCS 7127121 resolve | needs the local article copy, skipped in CI |
| T12 | Extras (weekly run): keepalived stop, 20 s VIP NIC link loss | informational |
| T13 | Stateful: writes are replicated to the peer | 30 s of writes, both logs identical, lag ≤ 20 records (1 s of writes) |
| T14 | Stateful: planned failover keeps every acknowledged write | writes during `systemctl stop microshift` (Node 01's pods keep running); 0 lost, 0 duplicates on Node 02 |
| T15 | Stateful: failback catches up before serving | Node 01 has every Node 02 write before its first ack; logs identical |
| T16 | Stateful: data survives a pod restart | delete the store pod; same records from the LVMS PVC |
| T17 | Extras (weekly run): replication link cut for 20 s | writes continue, peers converge after; informational |
| T18 | OPC-UA: planned failover keeps process state and writes | RTO ≤ 10 s, RPO 0 increments, 0 writes lost |
| T19 | OPC-UA: failback catches up over OPC-UA | outage ≤ 10 s, RPO 0, journals converged |
| T20 | OPC-UA: silent node loss | VRRP and replication cut, then VIP NIC down, for 20 s: no priority-0 advert reaches Node 02, so it waits the VRRP master-down interval (~3.6 s); RTO ≤ 10 s, RPO reported |
| T21 | OPC-UA: replication link cut | journal lag and convergence; informational |
| T22 | OPC-UA: PLC state survives a pod restart | delete the standby PLC pod; its first log line shows what it loaded from the PVC |
| T23 | OPC-UA: PLC failure on the active node | kill the PLC pod on Node 01; keepalived doesn't notice, the VIP stays; outage reported (informational) |
| T24 | Split brain | all traffic between the nodes dropped for 30 s; clients for segment A (Node 01), segment B (Node 02) and the VIP. Islands: nothing lost, journals identical, conflicts logged. Single-writer: converged, discarded writes reported |
| T26a–d | Direct clients (not in the article): one OPC-UA client per island knows both nodes and switches itself, next to the VIP client | Node 01 cut off for 20 s (island and replication links, VRRP as in T20), then back; replication link cut; island split (replication and cross links). Islands mode: write gap ≤ 1 s, 0 acked writes lost per client after the merge, one writer while clients see both nodes. Single-writer: informational. Needs the KVM lab's extra networks and client VMs, else skipped ([HLD §4.8](user-docs/HLD.md#48-client-side-failover-next-to-the-vip-t26)) |
| T27a–c | PRP (not in the article; group `prp`, on by default): `prp0`, a PRP pair over two LANs, carries a shadow VRRP instance and a ping stream; the VIPs and replication stay on the article's paths | One LAN cut (A, then B) for 20 s: the cut must be proven by the port counters, with no shadow VRRP transition and 0 pings lost. Both LANs cut as a control: the shadow instance must react (in the KVM lab it goes FAULT on both nodes, because the cut drops carrier). Skip with `--skip prp` / `SKIP_TEST_GROUPS=prp`; no `prp0` with `PRP_ENABLED=false` ([HLD §4.9](user-docs/HLD.md#49-prp-between-the-nodes-t27)) |
| T25a–d | Edge collapse (extra, weekly run) | DotNetBuggyApp leaks memory, spikes CPU and fills its disk on Node 01: it must be OOMKilled, throttled and evicted inside its namespace fence while the API server, the PLC and the VIP stay unaffected ([HLD §4.7](user-docs/HLD.md)) |

## Schedule

- **Weekly, Mondays at 16:30 Europe/Lisbon**, including the disruptive extras (T12, T17, T25). GitHub cron is UTC, so the workflow has two entries (`30 15 * * 1` for summer time, `30 16 * * 1` for winter time) and the `gate` job lets through only the one that is 16:30 in Lisbon that day. The lab is the maintainer's workstation: if it's off at 16:30, that week's run is missed, not retried.
- Also on pushes to `main` (code paths) and on manual dispatch. Runs never overlap (concurrency group `ushift-lab`); while one runs, at most one more waits.
- Replication mode follows run-number parity (odd single-writer, even islands), so the weekly runs normally alternate modes week to week; pushes and manual runs shift the parity.
- **Continuous runs are opt-in:** with the repo variable `CONTINUOUS_RUNS=true`, each run queues the next one when it finishes (job `next`), about 3 runs per hour. This was the default until Dec 2026 and produced the runs published before then.
- The dashboard keeps the last 500 runs. `gh-pages` is a single commit that each publish replaces. Artifacts are kept for 30 days.

## Lab topology and host prerequisites

Since 19 Nov 2026 the CI lab is the KVM lab on the maintainer's workstation: the playbook `lab/kvm/lab.yml` builds it (tag `up`) and makes it the CI runner (tag `runner`) ([OPERATIONS.md §4, §7](user-docs/OPERATIONS.md)). There the VIP NIC is `eth1` and VG `apps` sits on a second disk. The names below are from the earlier lab.

- Two RHEL 9.8 nodes registered to the Red Hat CDN, with root SSH access from the runner.
- **Management NIC** (`ens192`) carries SSH, VRRP adverts and MicroShift's `br-ex`.
- **VIP NIC** (`ens224`) has no address of its own: `vip_nic` removes its DHCP connection before MicroShift installs, otherwise MicroShift could build `br-ex` on the wrong NIC. Keepalived adds VIP1 (and later VIP2, primary on Node 02) there as a /32, with source policy routing and `arp_ignore`/`arp_announce`.
- **Time sync:** the `timesync` role points chrony at `NTP_SERVERS` (env/secret). The lab blocks the public NTP pool, and unsynchronized node clocks had drifted 2 s apart, which skews cross-node timings.
- **IPv6** stays disabled via sysctl. The `ipv6.disable=1` kernel argument is removed (with a reboot if needed), because OVN-Kubernetes crashes without `/proc/sys/net/ipv6`.
- **Storage**: app PVCs get their own LVM thin pool (Ring 2). Run `ansible/storage.yml` once: with a blank second disk (`STORAGE_APPS_DISK`, the KVM lab's choice) it becomes VG `apps`; otherwise the pool is carved from VG `rhel`. `site.yml` detects the layout; `MICROSHIFT_STORAGE_DRIVER=none` disables LVMS.
- **Argo CD**: microshift-gitops ships no `default` AppProject, so the workloads use a project scoped to this repo and their two namespaces.
- **Ports**: Route :80, NodePorts 30080 (HTTP), 30400 (TCP), 30500 (replicated store), 30484 (OPC-UA PLC) and 30485 (PLC role hook).

## Setup (once)

1. **Self-hosted runner** on a host that reaches the nodes (KVM lab: `lab/kvm/lab.yml -t runner` on the workstation; earlier: a RHEL bastion VM) running as a non-root user whose SSH key is authorized for root on both nodes. Install `git` and `python3.12`. The workflow builds the pinned toolchain itself (`tools/ci_setup.py`: ansible-core 2.20, ansible-lint, yamllint, the Python `kubernetes` client, collections from `ansible/requirements.yml`, cached in `~/.cache/1n1-ci`). The runner also needs `kubectl` or `kustomize` on its PATH (the kustomize lookup of `APP_DEPLOY_METHOD=direct`) and must reach port 6443 on both nodes: the `kubernetes.core` tasks run on the runner, with each node's kubeconfig copied to `~/.cache/1n1-ci/kube/`. Register it with the label `ushift-lab` and run it as a service. With SELinux enforcing, label `runsvc.sh` as `bin_t` (`semanage fcontext -a -t bin_t '<runner-dir>/runsvc\.sh'; restorecon`).
2. **Repo secrets** (masked in logs): `NODE0_HOST`, `NODE1_HOST`, `VIP_ADDRESS` (VIP1), optional `VIP2_ADDRESS`, `PULL_SECRET` (from console.redhat.com/openshift/install/pull-secret) and `ARGOCD_REPO_SSH_KEY`: the private key of a **read-only deploy key** on this repo, which Argo CD on each node uses to clone over SSH (works for private and public repos).
3. **Repo variables** (optional): `VIP2_ENABLED`, `VIP_INTERFACE` (default `ens224`; KVM lab `eth1`), `APP_DEPLOY_METHOD=direct` to skip Argo CD, `BUGGY_APP_ENABLED=true` to deploy the runaway app T25 needs, `WORKLOAD_PARTITIONING` (default `true`).
4. **Pages**: Settings → Pages → deploy from branch `gh-pages` / root (the first run creates the branch), or `gh api -X POST repos/<owner>/<repo>/pages -f 'source[branch]=gh-pages' -f 'source[path]=/'`. Each publish force-pushes `gh-pages`, which triggers GitHub's `pages-build-deployment`. The publish job also copies the site to `/var/www/1n1-dashboard` on the runner host if that directory exists (override with the `LAB_DASHBOARD_DIR` repo variable).
5. **Runner safety**: this is a public repo with a self-hosted runner. Pull requests run only the `lint` job, on a GitHub-hosted runner; the lab jobs run only for `main`. Also set Settings → Actions → "Require approval for all outside collaborators", and restrict the runner's group to this repository. See [SECURITY.md](SECURITY.md).

## Reports

Each run produces, all from the redacted results:
- `results/results.json`: everything the dashboard shows (claims, measurements, timelines, logs, replication mode, split-brain metrics, application metrics, resource usage per layer).
- `results/junit.xml`: JUnit XML with one suite per test group and one testcase per test ID. Measured values are in `<properties>`, details and evidence in `<system-out>`. It's also uploaded on its own as the `junit-<run_id>` artifact.
- A job summary table on the GitHub Actions run page.
- Badge data (`data/badges/*.json` on the dashboard): lab pass rate over 90 days, last run, planned-failover median, in shields.io endpoint format. The badges at the top of this README read them.
- Runs published before 4 Dec 2026 lost their GitHub Actions logs in a history rewrite. The dashboard keeps their results but hides the dead "logs" links (`run_logs_since` in `data/index.json`).
- Only runs that reached the tests are published, and the pass rate (dashboard and README badge) counts only them: it answers whether the guidance held when it was tested. A run that stopped before the tests (lint, deploy or test job failed) is counted per stage in `data/index.json` (`early_stops`) and shown as a total in the overview; its workflow log is the record. A stop before the tests is not necessarily a lab problem: the deploy can fail on MicroShift itself (FAILURES.md #26). Until Dec 2026 these runs were published as verdict `error` (313 of the 500 runs then on the dashboard, 302 of them in deploy); they are now part of the counts.
- Evidence files: probe CSVs, keepalived journals per event, gratuitous-ARP captures, rendered `keepalived.conf`.

## What gets published

Workflow logs, artifacts and the dashboard are public, so lab identifiers are kept out of them. `tools/run_tests.py` replaces hostnames, IPs, MACs and the domain with labels (`node01`, `<vip1>`, `<ip>`, ...). The workflow masks the GitHub secrets and the resolved node IPs in logs. Unredacted evidence stays on the runner in `~/1n1-ci-evidence/<run_id>/`.

## Secrets hygiene

Real values (pull secret, hosts, VIPs) live only in the gitignored `.env` and in GitHub repo secrets. `.env.example` is a template with placeholders. `tools/secret_scan.py` checks every tracked file for registry auth blobs, GitHub tokens, private keys and JWT-like tokens. It runs as the first step of the CI lint job and as a pre-commit hook (`git config core.hooksPath .githooks`). Red Hat's `rh-pre-commit` is recommended as well.

## Local run

```bash
cp .env.example .env   # fill in
set -a; . ./.env; set +a
(cd ansible && ansible-playbook storage.yml && ansible-playbook site.yml)
python3 -m pytest -q tests                                # unit tests, no lab needed
python3 tools/run_tests.py --results-dir results          # add --extras for T12; REPLICATION_MODE=islands for that mode
python3 tools/publish.py results/results.json site && python3 -m http.server -d site
```

### Local KVM lab

`lab/kvm/lab.yml` builds the same two-node lab as RHEL 9.8 VMs on a KVM workstation, then deploys and tests; the results go to a local site served on `127.0.0.1`. See [OPERATIONS.md §7](user-docs/OPERATIONS.md). For image-mode (bootc) nodes, see [IMAGE-MODE.md](user-docs/IMAGE-MODE.md).

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). Licensed under the [Apache License 2.0](LICENSE). 

