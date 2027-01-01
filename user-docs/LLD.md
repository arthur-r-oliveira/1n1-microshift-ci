# Low-level design

Companion to the [HLD](HLD.md). Paths are relative to the repository root.

## 1. Ansible

### 1.1 Plays

| Playbook | Purpose |
|---|---|
| `ansible/site.yml` | Full deployment. Roles run in this order: `timesync` → `nmstate` → `vip_nic` → `lab_nets` → `prp` → `microshift` → `keepalived` → `gitops` → `app` |
| `ansible/storage.yml` | One-time host preparation for LVMS: copies `/home` to `/var/home`, removes the `rhel/home` LV, makes `/home` a symlink, points users at `/var/home`. Idempotent. |
| `ansible/teardown.yml` | Removes the MicroShift stack after each CI run (see 1.4) |
| `ansible/rings.yml` | Read-only dump of each ring's live config on both nodes (HLD §4.7), raw output for operators, not published |
| `lab/kvm/lab.yml` | The local KVM lab, one tag per step (section 9, OPERATIONS.md §7) |
| `bootc/bootc.yml` | The image-mode node: bootc image, then qcow2 ([IMAGE-MODE.md](IMAGE-MODE.md)) |

The inventory (`ansible/inventory/hosts.yml`) defines `node01` and `node02`, with `ansible_host` taken from `NODE0_HOST` / `NODE1_HOST`, so no lab names are committed. With `LAB_SSH_CONFIG` set (the KVM lab's env file sets it), SSH uses that file (`-F`), which resolves the lab's `ushift-*` aliases.

### 1.2 Roles

| Role | What it does | Notes |
|---|---|---|
| `timesync` | Adds `server <x> iburst` for each `NTP_SERVERS` entry to `/etc/chrony.conf`, restarts chronyd, steps the clock, requires `Leap status: Normal` | Skipped when `NTP_SERVERS` is empty |
| `nmstate` | Installs `nmstate` (package mode), sets `keep_state_file_after_apply = true` in `/etc/nmstate/nmstate.conf`, enables `nmstate.service`. `tasks_from: apply` writes one state file to `/etc/nmstate/<name>.yml`, restarts `nmstate.service` when it differs from its `.applied` copy, then requires a matching `.applied` copy: `nmstatectl service` exits 0 even when a file fails (nmstate 2.2.64, RHEL 9.8) | The management NIC and `br-ex` are never declared, so nmstate leaves them alone |
| `vip_nic` | State file `10-vip`: the VIP NIC up, IPv4 and IPv6 off (this replaces its DHCP profile); sets `arp_ignore=1`, `arp_announce=2`, `rp_filter=2` | Must run before MicroShift (no second default route) |
| `lab_nets` | State file `20-lab-nets`: static addresses on the extra lab networks (replication, island A, island B), `<prefix>.11` on Node 01, `.12` on Node 02, no gateway, IPv6 off. `ignore-carrier=yes` for those NICs (`/etc/NetworkManager/conf.d/90-lab-nets.conf`): a link loss keeps the address, otherwise MicroShift reprograms the NodePort path and stalls sessions on the node's other NICs for 1–2 s (FAILURES.md #38) | Skipped for a network whose variables are unset. Runs before MicroShift, so `br-ex` stays on the management NIC |
| `prp` | Unless `PRP_ENABLED=false` (and when `PRP_IF_A`, `PRP_IF_B`, `PRP_NET` are set): loads `hsr` (if that fails, installs `kernel-modules-extra` for the running kernel in package mode and tries again; persisted in `/etc/modules-load.d`); `ignore-carrier=yes` for the ports and `prp0` (`/etc/NetworkManager/conf.d/91-prp.conf`); state file `30-prp`: the two PRP NICs up without addresses, and `prp0` as type `hsr` with `protocol: prp`, `multicast-spec: 0`, `<PRP_NET>.11` / `.12`, no gateway, IPv6 off. With PRP off, declares `prp0` absent, only where an earlier run wrote `30-prp` | Needs nmstate ≥ 2.2.59 (`hsr` with `protocol: prp`). Runs before MicroShift and keepalived |
| `microshift` | IPv6 via sysctl (removes the `ipv6.disable=1` kernel argument, reboots only if it was set); enables the rhocp/fast-datapath repos; installs `microshift` and `openshift-clients`; pull secret (`no_log`); `/etc/microshift/config.yaml` (the node's own address in `subjectAltNames`); `lvmd.yaml` with a free-space check; waits for the API; copies the node's kubeconfig to the controller (role `k8s`); waits for the router and DNS | `MICROSHIFT_STORAGE_DRIVER=none` disables LVMS |
| `keepalived` | Refreshes network facts; installs `keepalived` and `tcpdump`; the check script plus the app hooks in `/usr/libexec/keepalived/` (SELinux type `keepalived_unconfined_script_exec_t`); renders `keepalived.conf`; the handler **reloads** keepalived (with retries) | See section 2 |
| `gitops` | Enables `gitops-1.21` and installs `microshift-gitops` (a MicroShift restart when newly installed); waits for the Argo CD application controller | |
| `k8s` | Helper task files, no tasks of its own. `kubeconfig.yml` copies the kubeconfig MicroShift writes for the node's address (`/var/lib/microshift/resources/kubeadmin/<ip>/kubeconfig`) to `~/.cache/1n1-ci/kube/<host>.kubeconfig` on the controller, mode 0600. `wait.yml` polls a Deployment, StatefulSet or DaemonSet with `k8s_info` until it has rolled out (default 60 × 10 s) | The `kubernetes.core` modules run on the controller, delegated, so the nodes need no Python `kubernetes` client. The controller must reach port 6443 on each node |
| `app` | Applies the per-node ConfigMaps (`store-peer`: `PEER_URL`, `REPLICATION_MODE`; `plc-peer`: `PEER_OPCUA`, `REPLICATION_MODE`, `OPCUA_ENDPOINT` = `opc.tcp://<VIP1>:30484/`). The peer address is the peer's replication-network address when `REPL_IF`/`REPL_NET` are set, else its management address; the Argo CD repository secret from the deploy key (`no_log`); the AppProject `failover-ci` and the Applications (failover-probe, replicated-store, opcua-plc); waits for all three rollouts. All through `kubernetes.core.k8s` on the controller | `APP_DEPLOY_METHOD=direct` applies `apps/*` instead, built by the `kubernetes.core.kustomize` lookup (needs `kubectl` or `kustomize` on the controller's PATH) |

### 1.3 Inputs

| Variable (env) | Used for | In CI |
|---|---|---|
| `NODE0_HOST`, `NODE1_HOST` | Inventory hosts | secret |
| `VIP_ADDRESS`, `VIP2_ADDRESS`, `VIP2_ENABLED` | VIP1 (primary on Node 01); VIP2 (primary on Node 02, off by default) | secrets / variable |
| `VIP_INTERFACE` | VIP NIC (default `ens224`) | variable |
| `PULL_SECRET` | `/etc/crio/openshift-pull-secret` | secret |
| `ARGOCD_REPO_SSH_KEY` / `ARGOCD_REPO_SSH_KEY_FILE` | Argo CD repository secret (read-only deploy key) | secret / local file |
| `NTP_SERVERS` | chrony servers | secret |
| `MICROSHIFT_VERSION` | rhocp repo and package version (default 4.22) | dispatch input |
| `APP_REPO_URL`, `APP_REVISION` | Argo CD source (SSH URL; the run's commit SHA, so a push mid-run doesn't roll the workloads) | workflow env |
| `KEEPALIVED_VIRTUAL_SERVER` | Renders the article's LVS block literally (default off) | dispatch input |
| `TEARDOWN_KEEP_IMAGES` | Keep the CRI-O image cache on teardown (default true) | variable |
| `REPLICATION_MODE` | `single-writer` (default) or `islands`; written into the `store-peer` and `plc-peer` ConfigMaps | workflow step: odd run numbers single-writer, even islands; dispatch input `replication_mode` overrides |
| `REPL_IF` + `REPL_NET`, `ISLAND_A_IF` + `ISLAND_A_NET`, `ISLAND_B_IF` + `ISLAND_B_NET` | Extra lab networks (role `lab_nets`): NIC name and /24 prefix (first three octets) of the replication network and of each island's client network | variables (NIC names) / secrets (prefixes) |
| `CLIENT_A_HOST`, `CLIENT_B_HOST` | The island client VMs for T26 (SSH aliases); unset: T26 is skipped | secrets |
| `PRP_ENABLED`, `PRP_IF_A` + `PRP_IF_B`, `PRP_NET` | PRP (role `prp`, T27): on by default, `false` skips `prp0`; the two port NICs; the /24 prefix of `prp0`. With all set, keepalived gets the shadow instance `VI_PRP` on `prp0` (VRID 60, VIP `.10`); the VIP instances and replication are unchanged | variables / secret (prefix) |
| `SKIP_TEST_GROUPS` | Test groups `run_tests.py` leaves out (`--skip`), e.g. `prp` | variable |

### 1.3a Layered defense inputs

| Variable | Default | Effect |
|---|---|---|
| `WORKLOAD_PARTITIONING` | `true` | Ring 1: `reservedSystemCPUs`, static CPU manager, CRI-O management partition, `CPUAffinity` drop-ins. `false` removes every file |
| `microshift_reserved_cpus` | `0-1` | Platform CPUs (4 vCPU nodes: 2 for the platform, 2 for apps) |
| `microshift_system_reserved` | 1Gi memory, 2Gi ephemeral storage | Kept out of pod allocatable |
| `microshift_eviction` | memory 500Mi, nodefs 15%, inodes 10%, imagefs 15% | `evictionHard`; every signal is listed because the map replaces the kubelet defaults |
| `STORAGE_APPS_DISK` | empty | `storage.yml`: blank disk → VG `apps` + thin pool `thinpool`. Empty: thin pool `apps-thin` in the root VG after the `/home` move |
| `BUGGY_APP_ENABLED` | `false` | Deploy `apps/dotnet-buggy-app` (off until its image is public) |

The partitioning handlers run in a fixed order: reload systemd, then stop MicroShift and delete `/var/lib/kubelet/cpu_manager_state`, then restart crio, then start MicroShift. The kubelet refuses to start when the CPU manager policy changes and the old state file is still there.

`site.yml` detects the storage layout from `lvs`: the `apps` VG pool, then the root VG pool, then thick LVs in the root VG (the layout before this change). The `lvmd.yaml` device class stays `default`, so StorageClass `topolvm-provisioner` keeps working. Switching layouts needs `teardown_before`, because existing PVs point at LVs in the old place.

On image-mode hosts (`/run/ostree-booted`), `site.yml` skips the subscription-manager, dnf and grubby tasks and checks instead that the image ships the packages. See [IMAGE-MODE.md](IMAGE-MODE.md).

### 1.4 Teardown: what is removed and what is kept

**Removed:**
- keepalived is stopped (which releases the VIP);
- `microshift-cleanup-data --all [--keep-images]`;
- leftover kubelet volume mounts are unmounted;
- TopoLVM LVs (UUID-named) are removed;
- packages are removed: `microshift*`, `openshift-clients`, `keepalived`;
- these files are deleted: `/etc/microshift`, `/var/lib/microshift`, the pull secret, `keepalived.conf` and the hook scripts, the Argo CD repository secret file, `/var/lib/kubelet`, `/root/.kube/config`.

**Kept:** the enabled repos, the nmstate state files (VIP NIC, lab networks, `prp0`), sysctls and kernel arguments, chrony configuration, the `/home` move, and (by default) the image cache.

## 2. keepalived

Rendered from `ansible/roles/keepalived/templates/keepalived.conf.j2`, per node. keepalived speaks VRRPv2 by default [RFC3768]; the new master announces the VIP with gratuitous ARPs [RFC5227], [RFC5798].

- **`global_defs`:** `enable_script_security`, `script_user root`.
- **`vrrp_script MicroShift_keepalived_check`:** `interval 2`, `timeout 1`, `fall 1`, `rise 1`. The script (`microshift_check.py`, Python stdlib) requires `systemctl is-active microshift`, and the router to answer on the node IP at port 80 (0.3 s connect and 0.5 s total budget, as the earlier `curl` check).
- **`vrrp_script app_role_sync`:** `interval 2`, `timeout 2`. It re-sends the last VRRP state to the store (30500) and the PLC (30485). It always exits 0 and is tracked with `weight 0`, so it never affects VRRP.
- **One `vrrp_instance` per active VIP:**
  - state MASTER or BACKUP, priority 100 or 99, `advert_int 1`;
  - VRRP adverts on the management NIC, sent unicast (`unicast_src_ip`, `unicast_peer`);
  - `track_interface` on the VIP NIC;
  - `virtual_ipaddress <vip>/32 dev <vip-nic>`;
  - `virtual_rules` / `virtual_routes` (table 224/225): replies sourced from the VIP leave through the VIP NIC;
  - `notify_master|backup|fault` → `app_role.py <STATE>`, which writes `/run/keepalived-app-role` and PUTs the state to the store and the PLC.
- **Optional `virtual_server`** block (only when `keepalived_virtual_server` is true).

## 3. Workloads (`apps/`, synced by Argo CD)

All images come from **Red Hat Hardened Images** ([images.redhat.com](https://images.redhat.com/), `registry.access.redhat.com/hi/`, distroless: no shell). Every container runs non-root with `allowPrivilegeEscalation: false`, all capabilities dropped, the RuntimeDefault seccomp profile and a **read-only root filesystem** (an emptyDir provides `/tmp`). Per-node settings come from ConfigMaps that Ansible creates outside the synced path.

### 3.1 failover-probe

- nginx (`hi/nginx:1.30`) with our `nginx.conf` (ConfigMap `nginx-conf`: port 8080, root `/html`, pid and temp files in `/tmp`): serves `node=<nodeName>`. The init container (`hi/python:3.15`) writes the index with a Python one-liner.
- TCP responder (`hi/python:3.15`): port 9000, replies `node=<nodeName>`.
- Service: NodePort 30080 (HTTP) and 30400 (TCP); Route `failover-probe.apps.ci.local` on port 80.

### 3.2 replicated-store (`apps/replicated-store/src/server.py`, stdlib, `hi/python:3.15`)

- **Data:** `/data/log.jsonl` (append-only, fsync per write) and `/data/meta.json` (epoch). A record is `{seq, id, epoch, origin, ts, value}` in single-writer mode, `{origin, oseq, id, epoch, ts, value}` in islands mode.
- **API (port 8080, NodePort 30500):**

| Method | Behaviour |
|---|---|
| `POST /records {id, value}` | ACTIVE and not catching up only (otherwise 503). Idempotent on `id`. Append, then a synchronous push to the peer (300 ms); acknowledged even if the peer is down |
| `POST /replicate {role, records}` | Single-writer: applies in order; a gap returns 409 with `last_seq`. On a divergence (same `seq`, different `id`) a standby defers to an ACTIVE sender, an ACTIVE receiver keeps its log, and during catch-up the higher epoch wins; the losing tail is truncated, and the writes in it that this node acknowledged are listed in `discarded` (once each; an entry adopted back is removed) |
| `POST /replicate {vv, records}` (islands) | Adds the records it lacks (contiguous per origin) and replies with its own `vv` and the records the sender lacks |
| `GET /records?since=&limit=` | Catch-up and verification. In islands mode the log is served ordered by `(ts, origin, oseq)` with a derived `seq`, so converged nodes return identical lists |
| `GET /stats` | Mode, role, epoch, `last_seq`, `ids_sha256`, `peer_acked_seq`, lag, conflicts, `discarded`, `vv` (islands), catch-up info; metrics: `writes` (accepted), `repl_calls`, `repl_rtt_ms` (moving average, α = 0.2), `peer_sync_age_s` |
| `PUT /role?source=notify\|sync` | VRRP state from keepalived; a `sync` arriving within 3 s of a `notify` is ignored |

- **Background replicator:** single-writer: the ACTIVE pushes the unacknowledged tail every 500 ms (a standby never pushes). Islands: an anti-entropy exchange every 500 ms in any role.
- **Promotion:** epoch + 1, then catch-up from the peer (gives up after two failed connections). In islands mode, catch-up is the same exchange.
- **Divergence detection (single-writer):** every push carries `prev` (seq and id of the record before the batch) and the sender's `last_seq`. If the receiver holds a different record at `prev`, it answers 409 `diverged` and the sender backs off (50, 100, 200 … records) until the prefix matches. A standby also truncates any tail beyond the active's `last_seq`. The active pushes every 500 ms even with nothing new, so a divergence is found without new writes.
- **Mode switch:** records of the other mode on the PVC are skipped on load.

### 3.3 opcua-plc (`apps/opcua-plc/src/plc.py`, asyncua 2.1.0)

- **Images:** the `registry.access.redhat.com/hi/python:3.15-builder` init container runs `pip install --target /deps asyncua==2.1.0`; `registry.access.redhat.com/hi/python:3.15` (distroless) runs the PLC with `PYTHONPATH=/deps`.
- **Ports:** OPC-UA 4840 (NodePort 30484), listening on all addresses and **advertising `OPCUA_ENDPOINT`** (the VIP) in its endpoint descriptions; role endpoint 8081 (NodePort 30485, `PUT /role`, `GET /status`). Direct clients (T26) connect to a node's island-network address on the same NodePort.
- **Identity:** ApplicationUri `urn:1n1:plc:<node>`; the redundant set is `REDUNDANT_NODES` (default `node01,node02`).
- **State:** `/data/state.json` (counter, setpoint, epoch; in islands mode also the per-node `counts` and the conflict count) and `/data/journal.jsonl` (setpoint journal), on an LVMS PVC.
- **Address space** (namespace `urn:1n1:plc`, string node IDs `PLC.<name>`):

| Node | Meaning |
|---|---|
| `Line1/Counter` (Int64) | Production counter; +1 every 100 ms while ACTIVE |
| `Line1/Temperature` (Double) | Simulated sine |
| `Line1/Setpoint` (Double), `Line1/Sequence` (Int64) | Last setpoint, journal length |
| `Status/Node`, `Status/Role`, `Status/Epoch`, `Status/Conflicts` | Own status |
| `Status/SetpointConflicts` (Int64) | Islands: concurrent setpoint writes resolved by last write wins |
| `Status/PeerRole`, `Status/PeerServiceLevel`, `Status/PeerLastSync` | Peer status, learned over OPC-UA |
| `Server/ServiceLevel` (standard, i=2267) | 255 active (Healthy); standby 200 in islands mode (Healthy: takes writes), 100 in single-writer mode (Degraded: read-only); 1 catching up (NoData) [OPCUA-P4-SL] |
| `Server/ServerRedundancy/RedundancySupport` | Hot. Sessions aren't mirrored, so this is non-transparent redundancy for clients that know both servers; see [REFERENCES](REFERENCES.md#conformance-note-opc-ua-redundancy) |
| `Server/ServerRedundancy/ServerUriArray` | Both servers' ApplicationUris (added as a property; the object's type stays `ServerRedundancyType`) |

- **Methods (on `PLC`):**

| Method | Behaviour |
|---|---|
| `WriteSetpoint(Double) → Int64 seq` | Single-writer: ACTIVE only (otherwise `BadInvalidState`); journal append (fsync), then a synchronous `Replicate` to the peer (300 ms). Islands: **any role** (active-active), refused only while catching up; journal append, then one synchronous exchange of at most `WRITE_SYNC_S` (0.1 s), and only over a peer session that is already open: after a node loss the survivor acks locally instead of waiting for a reconnect. Idempotent on the value. In islands mode the entry carries `origin`, `oseq` and the writer's version vector |
| `Replicate(String json) → String json` | Peer-facing. Single-writer: applies journal entries (standby-defers and epoch rules); a standby mirrors the counter, setpoint and epoch. Islands: merges entries and counts, and replies with what the caller lacks |
| `GetJournal(Int64 since) → String json` | Status plus up to 500 entries from `since` |

- **Replication loop:** single-writer: the active PLC pushes every 100 ms, re-sending a 50-entry overlap behind the peer's acknowledged position. Islands: anti-entropy every 100 ms when active, every 1 s otherwise.
- **Promotion:** catch-up through `GetJournal(len - 50)`; counter = max(own, peer). Islands: one or more exchanges until nothing is missing.
- **Start (islands):** the same catch-up before the PLC reports anything but ServiceLevel 1, because a STANDBY takes writes in this mode.
- **Divergence detection (single-writer):** like the store, a push carries `prev`; a mismatch returns `diverged` and the sender backs off until the prefix matches, so a divergence deeper than the 50-entry overlap is found. A standby truncates any tail beyond the active's `last_seq`.
- **Metrics in `/status`:** `writes` (accepted `WriteSetpoint` calls), `repl_calls`, `repl_rtt_ms` (moving average of the OPC-UA calls to the peer), `peer_sync_age_s`.
- **Role lease:** ACTIVE lasts `ROLE_LEASE_S` (3 s) after the last MASTER message from keepalived (notify, or the sync hook every 2 s; the hooks call the PLC first). Without a renewal the PLC steps down by itself. Set to 0 to disable (the localhost tests do).
- **Single-writer divergence rules:** a standby receiving entries from the current ACTIVE always defers to it (after a split the side that kept the VIP can hold the lower epoch, and only the active pushes). An ACTIVE receiving entries from another ACTIVE (just after a split heals) keeps its journal: neither yields until VRRP demotes one. During catch-up the higher epoch wins and the loser truncates its tail. Entries this node acknowledged and had to drop show up in `status.discarded`, once each. Epochs are the same idea as terms or view numbers in replication protocols [DS4 §Fault tolerance], [RAFT].
- **Islands merge rules:**
  - entries are added only when they are the next `oseq` from their origin, so a merge is idempotent and order-independent;
  - the counter is the sum of the per-node maxima (G-counter) [CRDT];
  - the setpoint is the entry with the highest `(ts, origin)`;
  - two entries are concurrent when neither writer's version vector covers the other, and each concurrent pair is logged in `setpoint_conflict_log` [VV].

### 3.4 dotnet-buggy-app (DotNetBuggyApp, `hi/aspnet-runtime:8.0`)

The runaway workload for T25. Endpoints: `/triggerMemoryLeak` (1 MiB every 10 ms, never answers), `/triggerCpuSpike?seconds&threads` and `/triggerDiskFill?mb&path`. The last two return 202 and run in the background. The fence:

| Object | Values |
|---|---|
| Container limits | cpu 500m, memory 384Mi, ephemeral storage 512Mi (requests 100m / 256Mi / 128Mi) |
| LimitRange | the same as defaults; max 1 CPU / 512Mi / 1Gi per container, 512Mi per pod |
| ResourceQuota | 2 pods; limits 1 CPU, 768Mi, 1Gi ephemeral; **0 PVCs**, 0 storage, 1 NodePort, 0 load balancers |
| NetworkPolicy | ingress on 8881 only; no egress |
| `/tmp` | emptyDir, sizeLimit 256Mi (the disk-fill target) |

NodePort 30881, node-local (the test triggers Node 01's pod). Minidumps are off; they would fill the ephemeral budget. `DOTNET_GCHeapHardLimit` is 1 GiB, above the container limit, so the leak always ends in the kernel's OOM kill. T25 restarts the pod before each phase, so one phase can't decide the next.

## 4. Tests (`tools/run_tests.py`)

### 4.1 Groups

`static`, `failover`, `stateful`, `opcua`, `splitbrain`, `direct`, `prp`, `gitops`, `maintenance` and `links` run every time (`direct` reports skip without the island clients, `prp` without `prp0`). `--skip <groups>` (default `$SKIP_TEST_GROUPS`) leaves groups out, e.g. `--skip prp`. `extras` and `edge` run in the weekly scheduled run or with `--extras` (T12, T17, T25). Each group catches its own exceptions and reports them as `ERR-<group>`.

### 4.2 Metrics

| Metric | Definition |
|---|---|
| Downtime (probe) | Last successful sample before the first failure → first successful sample after the last failure |
| Switch | Trigger → first successful answer from the new node |
| RTO (OPC-UA) | Trigger → first data change received from the new server |
| Outage (OPC-UA) | Last data change from the old server → first data change from the new one |
| Session recovery | Client detects the broken session (0.5 s without data) → new session established |
| RPO (process) | Last counter value seen from the old server − (first value from the new server − 1); in increments, and in seconds at 10 Hz |
| RPO (writes) | Acknowledged writes (store records, PLC setpoints) missing on the surviving or recovered node |
| Application outage (T23) | Longest gap in the client's data changes after the PLC pod is killed |
| Segment B served after (T24) | Split → first write acknowledged by Node 02 for its segment's client |
| Single ACTIVE after heal (T24) | Link back → Node 01 ACTIVE and Node 02 STANDBY |
| Reconverged after heal (T24) | Link back → both PLCs hold the same journal, setpoint and version vector, and both stores the same `ids_sha256` (writers paused at the heal) |
| Write gap (T26) | Longest interval between two acknowledged writes of one island client (it writes every 100 ms), over the event window ± 1 s. Measured on the client's own clock; the window is mapped with an SSH round-trip clock offset |
| Read gap (T26) | Longest interval without a heartbeat (`Temperature`, 100 ms) from any server the client has a session on |
| Lost writes (T26) | Per client: writes it had acknowledged in a phase that Node 01's journal doesn't hold after the merge |
| Client latency | Round trip of each acknowledged store write and PLC `WriteSetpoint`, and of each successful probe request; p50/p95/p99/max per run |
| Application metrics | Per node and app, every 2 s (`APP_METRICS_S`): replication lag, time since the last peer sync, replication round trip, writes per second, active or standby |
| Resources | Per layer and node, every 5 s: CPU in millicores, working-set memory in MB, block IO in KB/s; per NIC KB/s; file system and VG usage every 30 s |

RTO and RPO follow NIST SP 800-34's definitions [NIST-800-34], measured from the client's side. Reference keys in brackets point to [REFERENCES.md](REFERENCES.md).

### 4.3 Catalogue

| ID | Claim (KCS 7127121) | Trigger | Pass criteria |
|---|---|---|---|
| T01 | Keepalived from the Red Hat distribution | – | Vendor Red Hat, AppStream repo |
| T02 | MicroShift doesn't cluster | – | One node per instance |
| T03 | Primary 100, backup 99, 2 s check, VIP on Node 01 | – | Rendered config and VIP holder |
| T04 | Failing check → FAULT | `systemctl stop microshift` | FAULT within 2 × interval + 1 s, preceded by the check script's failure |
| T05 / T06 | ~3 s for web / NodePort | same | First answer from Node 02 ≤ 4 s (`FAILOVER_THRESHOLD_S`); downtime reported |
| T07 | Backup takes the VIP, sends gratuitous ARPs | same | MASTER on Node 02, gratuitous ARP in the journal or tcpdump |
| T08 | Transparent failback | `systemctl start microshift` | VIP back, downtime ≤ 4 s |
| T09 / T09b | GitOps keeps nodes consistent | delete a deployment on Node 02 | Synced/Healthy at the same revision; self-heal. On failure the evidence lists the out-of-sync resources, Argo CD's conditions and last operation, and (T09b) the workload's objects and events |
| T10 | Maintenance on both nodes = outage | simultaneous restart | Both nodes went through FAULT |
| T11 | Article links resolve | – | Local copy only; 401/403/429 count as not verifiable |
| T12 | (extra) keepalived stop, VIP NIC link loss | – | Informational |
| T13–T16 | Store: replication, failover, failback catch-up, PVC persistence | stop/start MicroShift, delete the pod | 0 lost, 0 duplicates, single ACTIVE, catch-up before serving |
| T17 | (extra) store replication link cut | iptables 20 s | Informational |
| T18 | OPC-UA planned failover | stop MicroShift | RTO ≤ 10 s (`OPCUA_RTO_LIMIT_S`), RPO 0, 0 writes lost |
| T19 | OPC-UA planned failback | start MicroShift | Outage ≤ 10 s, RPO 0, journals converged |
| T20 | OPC-UA silent node loss | on Node 01, in one unit: VRRP and replication cut, then VIP NIC down, 20 s (no priority-0 advert reaches Node 02) | RTO ≤ 10 s; RPO reported |
| T21 | OPC-UA replication link cut | port 30484 dropped between the nodes for 20 s | Informational: lag, convergence |
| T22 | PLC state survives a pod restart | delete the standby PLC pod | The replacement's first log line (written after reading the PVC, before any peer contact) shows the journal and counter it had |
| T23 | PLC failure on the active node isn't seen by keepalived | force-delete the PLC pod on Node 01 | Informational: VIP holder and the client's outage until the pod is back |
| T25a | Edge collapse (extra): memory; each T25 phase starts from a new pod | `/triggerMemoryLeak` on Node 01 | `OOMKilled` within 90 s; opcua-plc and store restart counts unchanged |
| T25b | Edge collapse (extra): CPU | `/triggerCpuSpike?seconds=60&threads=4` | The container's `nr_throttled` grows; API `/readyz` longest gap ≤ 2 s on both nodes (`EDGE_API_GAP_S`); PLC longest gap ≤ 2 s (`EDGE_PLC_GAP_S`) |
| T25c | Edge collapse (extra): disk | `/triggerDiskFill?mb=400&path=/tmp` | Kubelet `Evicted` Event within 150 s (on Kubernetes 1.35 the evicted pod ends `Succeeded`, FAILURES.md #32); node never `DiskPressure`; `/var` free stays above 15% (`EDGE_NODEFS_MIN_PCT`) |
| T25d | Edge collapse (extra): whole event | – | No VRRP state change on either node, VIP still on Node 01, MicroShift `NRestarts`/PID and etcd's start time unchanged, API and PLC gaps within the limits |
| T26a | (not in the article) Direct clients, node loss | Cut Node 01's replication and island links for 20 s (`DIRECT_LOSS_S`, `virsh domif-setlink`) and isolate its VRRP and VIP NIC as T20 does (`isolate_cmd`), then restore. Management stays up | Islands: island A's write gap ≤ 1 s (`DIRECT_GAP_LIMIT_S`), writes acked on Node 02, 0 lost. The VIP client's RTO for the same event is reported. Single-writer: info |
| T26b | (not in the article) Direct clients, node back | resume | Islands: island A back on Node 01 with 0 failed write attempts, 0 lost, journals converged. Single-writer: info |
| T26c | (not in the article) Direct clients, replication link cut | `virsh domif-setlink` both replication NICs down, 30 s (`DIRECT_CUT_S`) | Islands: both clients write only to Node 01 (highest ServiceLevel), 0 new setpoint conflicts, 0 lost. Single-writer: info |
| T26d | (not in the article) Direct clients, island split | replication NICs plus Node 01's island-B NIC and Node 02's island-A NIC down, 30 s | Islands: island B's write gap ≤ 1 s with writes on Node 02, 0 lost per client, journals converged, ≥ 1 setpoint conflict logged. Single-writer: info |
| T27a / T27b | (not in the article) PRP, one LAN cut | Group `prp`, needs `prp0`. `virsh domif-setlink` LAN A (then LAN B) down on both nodes, 20 s (`PRP_CUT_S`), during a 100/s ping Node 01 → Node 02 over `prp0` | Cut proven (the cut port's `rx_packets` on Node 01 stop, the other port's grow); no state change of the shadow instance `VI_PRP` on either node; 0 pings lost, 0 duplicates |
| T27c | (not in the article) PRP, both LANs cut (control) | both LANs down on both nodes, 20 s | `VI_PRP` changes state on both nodes, and Node 01 holds the shadow VIP again after the heal. Reports the outcome: split (both MASTER) or FAULT on both (`prp0` down because the cut drops carrier) |
| T24 | Split brain | all traffic between the nodes dropped on both nodes at once (`INPUT`/`OUTPUT` plus raw `PREROUTING`), 30 s (`SPLIT_SECONDS`); clients for segment A (Node 01), segment B (Node 02) and the VIP | Islands: both islands served, 0 acked writes lost (PLC and store), journals identical, setpoints equal, ≥ 1 conflict logged, single ACTIVE and reconvergence measured. Single-writer: converged on Node 01's history and every lost write reported as discarded (warning when writes were discarded, fail otherwise). VIP contention on the flat lab network is reported, not gated |

Every disruption goes through `disruption()` and `record_event()`, which collect the probe samples, both nodes' keepalived journals and the store/PLC status lines.

### 4.4 Unit tests (`tests/`, pytest, run in the lint job)

| File | Covers |
|---|---|
| `test_plc_replication.py` | Single-writer: epoch rule, the standby-defers rule after a split, persistence. Islands: union merge, LWW and conflict logging, causal writes aren't conflicts, tie-break, idempotent and out-of-order merges, G-counter, persistence |
| `test_store_replication.py` | Gaps, standby-defers, an active keeping its log, islands union with identical order, persistence |
| `test_app_metrics.py` | Percentiles, series with rates and gaps for unreachable instances, the index summary |
| `test_edge_collapse.py` | `config.yaml.j2` with partitioning on and off, all four eviction signals, log rotation bounds, `lvmd.yaml.j2` for the three layouts, `CPUAffinity`-only drop-ins, the buggy app's limits against its LimitRange and quota, T25's pod and availability helpers, the `https-status` probe |
| `test_split_local.py` | Two real store and PLC processes on localhost with a TCP proxy that cuts the link (`split_proxy.py`): a split with both sides active, then a heal, in both modes |
| `test_prp.py` | `VI_PRP` rendered only with PRP, on `prp0`, with the VIP instance byte-identical with and without it (and still first for T03); replication peer unaffected; PRP on by default, VRRP on management; cuts leave `prp0` alone; `journal()` hides `VI_PRP` lines unless asked; ping summary parsing; `--skip prp`; the index summary's PRP fields |
| `test_keepalived_hooks.py` | The three keepalived hooks rendered and run against local HTTP servers: check exit codes (MicroShift inactive, router closed or silent), the notify hook records the state and PUTs it to the PLC first, then the store; a silent peer costs at most the 0.5 s budget; the sync hook re-sends the recorded state or nothing, and exits 0 |
| `test_ci.py` | `tools/ci.py`: the Lisbon gate per UTC offset, run-number parity, masking (only `::add-mask::` lines), keeping and restoring results (pruned after 7 days), the early-stop stage, the dashboard copy; every workflow step's subcommand exists |
| `test_libvirt_upload.py` | `lab/kvm/library/libvirt_upload.py` against a fake libvirt connection: volume XML, all bytes streamed, idempotent by name, check mode, the volume removed after a failed upload |
| `test_policy.py` | The repository rules (section 10): no shell scripts, no shell/raw/script tasks or nmcli, a reason on every `command` task, single-command workflow steps; and that each check catches a violation |
| `test_direct_local.py` | Client-side failover: two real PLCs and two `DualWatcher` island clients; peer and cross links through `split_proxy.py --blackhole` (silent cut), node loss as `SIGSTOP`. Redundancy nodes and ServiceLevel per mode, STANDBY writes only in islands, node loss and return, replication-only cut, island split. Timing gate 1.5 s here (the lab gates at 1 s) |

Each test loads its own copy of the app module with its own data directory (`conftest.py`), so no state leaks between tests.

### 4.5 Application metrics (`tools/app_metrics.py`)

- `Poller` runs on the runner for the whole test run and reads `http://<node-ip>:30500/stats` and `:30485/status` on both nodes. It uses direct node addresses, so an instance that lost the VIP is still seen; an unreachable instance becomes a gap in the series, not a zero.
- Each test client hands over its latencies when it stops (`Writer.latencies()`, `Watcher.write_ms`); probe latencies come from the prober's samples.
- `summarize()` produces:
  - per `nodeXX/app` series (`t`, `lag`, `peer_sync_age_s`, `repl_rtt_ms`, `writes_per_s`, `active`);
  - percentile summaries;
  - the last reported counters;
  - client latency percentiles.

### 4.6 Resource sampling

- `tools/node_sampler.py` runs on each node (`/run/ci-sampler.py`, transient unit `ci-sampler-<t>`, `CPUWeight=10`). It uses the system Python 3.9 and the stdlib only.
- Every `RESOURCE_SAMPLE_S` (default 5 s) it reads:
  - per cgroup: `cpu.stat` `usage_usec`, `io.stat` bytes, `memory.current` − `inactive_file`;
  - node totals: `/proc/stat`, `/proc/meminfo`, `/proc/diskstats`;
  - per NIC: `/proc/net/dev`;
  - every 6th sample: `statvfs` and `vgs`.
- **Attribution:**

| Layer | cgroups |
|---|---|
| keepalived | `system.slice/keepalived*` |
| microshift | `system.slice/microshift*` (with etcd) |
| crio | `system.slice/crio*` (CRI-O and conmon scopes) |
| ovs | `system.slice/ovs*`, `openvswitch*` |
| `app:<ns>` | pod slices under `kubepods.slice` whose pod (looked up with `crictl pods`) is in `failover-probe`, `replicated-store` or `opcua-plc` |
| platform-pods | every other pod |
| os | node total − all of the above |

- It writes rates since the previous sample, so a cgroup that restarts doesn't produce negative values (a new cgroup counts from its second sample).
- `tools/resources.py` starts it before the first test and stops it at the end. It fetches the JSONL and builds the per-layer series and summaries (avg, p95, max) plus NIC and storage figures.

## 5. Reports

| Output | Content |
|---|---|
| `results/results.json` (redacted) | Run metadata, environment versions, `tests[]` (`id, title, claim, doc, doc_url, status, value, unit, threshold, details, evidence, group, duration_s`), `timelines`, `logs`, `store`, `opcua`, `replication_mode`, `splitbrain` (T24 metrics), `app_metrics` (series, summaries, client latency), `resources` (per node: series, summaries, NICs, storage; disruption times) |
| `results/junit.xml` | One suite per group, one testcase per ID; values in `<properties>`, details and evidence in `<system-out>` |
| Job summary | Markdown table on the Actions run page |
| Evidence files | Probe CSVs, keepalived journals per event, gratuitous-ARP captures, rendered `keepalived.conf` |
| `site/data/index.json` | One summary per run (verdict, counts, per-target downtime, per-test status and value, store/OPC-UA metrics, replication mode, split-brain metrics, client latency p95 and Node 01's replication lag and round trip, per-layer CPU and memory averages, `tests_version`, and `failed_stage` for runs that stopped early) plus test titles; last 500 runs |
| `site/data/badges/*.json` | shields.io endpoint files for the README: `pass-rate` (last 7 days, current test definitions, runs that stopped early count as not passed), `last-run`, `failover` (median T05 time to Node 02's first answer) |
| `site/data/runs/<id>.json` | Full results per run (the deep dive) |
| `site/index.html`, `app.js`, `style.css` (from `dashboard/`) | Three tabs. **Why it matters** (default, `#why`): headline tiles; three animations: (1) a replay of the latest passing run's `failover` and `opcua-nodeloss` timelines (`route-http`, 100 ms samples, trigger 3 s after the start); (2) a schematic of T26's direct OPC UA clients per replication mode, from the latest run's `direct` summary (`write_gap_s`, `switches`, `vip.rto_s`), tagged "unconfirmed" below 10 runs in that mode; (3) a replay of `store-failover`, `store-failback` and `split-brain` (latest passing run per mode) from `app_metrics.series` (role, lag, writes per second per store, 2 s polls, aligned by `resources.events`), the `store-write` timelines and the `store` / `splitbrain` summaries; persona cards with the pass counts of the tests behind them, a footprint table (Red Hat's published minimums, static, with sources) and Node 01's per-layer CPU and memory, and trade-offs. Its figures cover the current test definitions over the last 90 days, whatever the CI results filters say. **CI results** (`#overview`) and **Run details** (`#run=<id>`) as before |

Unredacted copies stay on the runner in `RAW_EVIDENCE_DIR/<run_id>/`.

## 6. CI workflow (`.github/workflows/validate.yml`)

| Job | Condition | What it does |
|---|---|---|
| `gate` | always; GitHub-hosted runner, RHEL 9 UBI container | Scheduled runs: passes only the cron entry that is 16:30 Europe/Lisbon that day (`30 15 * * 1` in summer time, `30 16 * * 1` in winter time); other events pass |
| `lint` | gate passed; GitHub-hosted runner, steps in a RHEL 9 UBI container (`ubi9/python-312`) | Secret scan, toolchain (`tools/ci_setup.py`), yamllint, ansible-lint (the node playbooks, then `lab/kvm/lab.yml` and `bootc/bootc.yml`), Python syntax, **unit tests** (`pytest tests`) |
| `deploy` | after lint; not a PR; `main` only | Masks identifiers; sets `REPLICATION_MODE`; optional `teardown_before`; `site.yml` with per-task timing |
| `test` | after deploy | Sets `REPLICATION_MODE`; `run_tests.py` (`--extras` on scheduled runs or on request); uploads results and JUnit |
| `publish` | `main`, not a PR, not cancelled, gate passed; also when lint, deploy or test failed | Adds the run to `gh-pages` (re-published as a single commit), copies the site to the lab dashboard directory. Writes `run_logs_since` to the index so the dashboard hides Actions links of runs whose logs were deleted. A run without results gets a stub (`publish.py --stub <stage>`: verdict `error`, the stage that failed), which `publish.py` only counts in `index.early_stops.by_stage` (no per-run entry); it also folds early stops published before Dec 2026 into those counts. Full-history checkout, so `publish.py` can tell each run's test-definition version (`tools/test_versions.json`) from git ancestry |
| `teardown` | always, unless a dispatch sets `teardown_after=false` | `teardown.yml` |
| `next` | not cancelled; lint passed; `main`; `CONTINUOUS_RUNS` = `true` (opt-in) | Dispatches the next run with `GITHUB_TOKEN` |

**Triggers:** push to `main` (paths filter), PRs (lint only), `30 15 * * 1` and `30 16 * * 1` (weekly with extras, one entry per Lisbon UTC offset, see `gate`), manual dispatch (inputs: `microshift_version`, `teardown_before`, `teardown_after`, `run_extras`, `keepalived_virtual_server`, `replication_mode` = auto, single-writer or islands). Concurrency group `ushift-lab`, never cancelling a run in progress.

## 7. Redaction and secrets

- `run_tests.py` replaces, in results, evidence and console output:
  - node names, FQDNs and short names → `node01` / `node02`;
  - the domain → `<domain>`;
  - node IPs → `<nodeXX-ip>`, their addresses on the extra lab networks → `<nodeXX-repl-ip>`, `<nodeXX-isla-ip>`, `<nodeXX-islb-ip>`, the gateway → `<gateway>`, VIPs → `<vip1>` / `<vip2>`;
  - the island client hosts → `client-a` / `client-b`;
  - other private IPs → `<ip>`, MACs → `<mac>`.
- The workflow masks the secrets and the resolved node IPs, short names and domain in logs.
- `tools/secret_scan.py` (CI and `.githooks/pre-commit`) blocks registry auth blobs, GitHub tokens, private keys, JWT-like tokens and OCM/registry service-account tokens.

## 8. Ports

| Port | Where | Purpose |
|---|---|---|
| VRRP (IP protocol 112) | Management NIC, unicast | keepalived adverts |
| 80 | VIP / node | Route (failover-probe) |
| 30080, 30400 | VIP / node | failover-probe HTTP, TCP |
| 30500 | VIP (clients), node IP or replication-network IP (peer) | replicated-store API and replication |
| 30484 | VIP (clients), island-network IPs (T26 clients), node IP or replication-network IP (peer) | OPC-UA PLC, client and replication |
| 30485 | Node IP (local hooks) | PLC role endpoint |
| 8008 | Bastion | Lab dashboard (httpd) |

## 9. Lab networks (KVM lab, `lab/kvm/lab.yml`)

| Network | Kind | NICs | Addresses | Carries |
|---|---|---|---|---|
| `ushift` | NAT | both nodes (management + VIP NIC), runner host, client VMs (management) | DHCP reservations | SSH, VRRP, VIP clients |
| `ushift-repl` | isolated (no host address) | both nodes | `.11`, `.12` | PLC and store replication |
| `ushift-isla` | isolated | both nodes, client A | `.11`, `.12`, client `.21` | island A's client |
| `ushift-islb` | isolated | both nodes, client B | `.11`, `.12`, client `.22` | island B's client |
| `ushift-prpa`, `ushift-prpb` | isolated | both nodes | none on the ports; `prp0` gets `.11`, `.12` in `PRP_NET` | PRP LAN A and B: `prp0` with T27's shadow VRRP instance and ping stream |

`lab.yml -t up` defines every node NIC when it creates the VM: management and VIP on `ushift`, then one per isolated network in `lab_extra_nets` order (`lab/kvm/vars.yml`). The RHEL guest image names them `eth0`–`eth6` in that order (checked on VMs rebuilt with `lab.yml` on 1 Jan 2027, the same names the hot-plugged VMs from `lab.sh` had). The env step finds each name by MAC (`ip -j -d link`, permanent address for the PRP ports) and checks it is the same on both nodes, since the roles take one name per network. VMs built before by `lab.sh` had these NICs hot-plugged and are reused as they are. The prefixes are four /24s in `lab_extra_nets` (`prpa` and `prpb` share one); they live in the lab env file and repo secrets, not in results.

## 10. Automation rules and `command` exceptions

No shell scripts: automation is Ansible with native modules, and helpers are Python (the keepalived hooks, `tools/ci.py`, `tools/ci_setup.py`, the pre-commit hook). No `shell`, `raw` or `script` tasks. Host networking is nmstate state files (role `nmstate`), never `nmcli`. Every workflow `run:` is a single command. `tests/test_policy.py` enforces all of this, in the lint job and locally.

A `command` task is allowed only where no module fits, with `# noqa: command-instead-of-module -- <reason>` on the line. The exceptions (`grep -rn "noqa: command-instead-of-module" ansible lab bootc`):

| Where | Command | Why no module |
|---|---|---|
| `roles/microshift/tasks/ipv6.yml` | `grubby --info=DEFAULT`, `grubby --remove-args=ipv6.disable=1` | No module reads or edits kernel arguments |
| `roles/microshift/tasks/main.yml` | `crictl images`, `journalctl -u microshift` (diagnostics when the router or DNS don't come up) | No module reads CRI-O's image list or the journal |
| `roles/timesync/tasks/main.yml` | `chronyc waitsync`, `chronyc -a makestep`, `chronyc tracking` | No chrony module |
| `storage.yml` | `wipefs --no-act` | No module detects disk signatures without writing |
| `storage.yml` | `semanage fcontext -a -e /home /var/home` | `sefcontext` has no equivalence (`-e`) rules |
| `storage.yml` | `rsync -aAXH /home/ /var/home/` | A copy on the node; `synchronize` copies from the controller |
| `storage.yml` | `restorecon -R /var/home` | No module restores file contexts |
| `teardown.yml` | `microshift-cleanup-data --all` | Vendor cleanup tool |
| `teardown.yml` | `umount -l` | `mount` has no lazy unmount |
| `rings.yml` | `taskset -cp`, `oc get`, and the ring queries (`nproc`, `lscpu`, `vgs`, `lvs`, `df`, `du`, `oc`) | Read-only; their raw output is what the playbook shows |
| `lab/kvm/lab.yml` | `ip -j -d link show` | Read-only; no fact has a NIC's permanent MAC |
| `lab/kvm/lab.yml` | `git rev-parse`, `git status --porcelain` | Read-only; the `git` module only clones and checks out |
| `lab/kvm/lab.yml` | `ansible-playbook storage.yml site.yml`, `tools/run_tests.py`, `tools/publish.py` | The child playbook run with the lab's environment, the test harness, the site generator |
| `lab/kvm/tasks/runner.yml` | `./config.sh` | The GitHub runner's own configuration tool |
| `lab/kvm/tasks/runner.yml` | `loginctl enable-linger` | No module sets systemd-logind linger |
| `bootc/bootc.yml` | `subscription-manager repos --list` | Read-only; `rhsm_repository` can't list what is available |

One module is local: `lab/kvm/library/libvirt_upload.py` streams a file into a libvirt volume, which `community.libvirt.virt_volume` can't (it replaced `virsh vol-upload`).
