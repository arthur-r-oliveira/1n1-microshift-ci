# Low-level design

Companion to the [HLD](HLD.md). Paths are relative to the repository root.

## 1. Ansible

### 1.1 Plays

| Playbook | Purpose |
|---|---|
| `ansible/site.yml` | Full deployment. Roles run in this order: `timesync` → `vip_nic` → `microshift` → `keepalived` → `gitops` → `app` |
| `ansible/storage.yml` | One-time host preparation for LVMS: copies `/home` to `/var/home`, removes the `rhel/home` LV, makes `/home` a symlink, points users at `/var/home`. Idempotent. |
| `ansible/teardown.yml` | Removes the MicroShift stack after each CI run (see 1.4) |

The inventory (`ansible/inventory/hosts.yml`) defines `node01` and `node02`, with `ansible_host` taken from `NODE0_HOST` / `NODE1_HOST`, so no lab names are committed.

### 1.2 Roles

| Role | What it does | Notes |
|---|---|---|
| `timesync` | Adds `server <x> iburst` for each `NTP_SERVERS` entry to `/etc/chrony.conf`, restarts chronyd, steps the clock, requires `Leap status: Normal` | Skipped when `NTP_SERVERS` is empty |
| `vip_nic` | Gives the VIP NIC an address-less NetworkManager connection (removes its DHCP profile); sets `arp_ignore=1`, `arp_announce=2`, `rp_filter=2` | Must run before MicroShift (no second default route) |
| `microshift` | IPv6 via sysctl (removes the `ipv6.disable=1` kernel argument, reboots only if it was set); enables the rhocp/fast-datapath repos; installs `microshift` and `openshift-clients`; pull secret (`no_log`); `/etc/microshift/config.yaml`; `lvmd.yaml` with a free-space check; waits for the API, router and DNS | `MICROSHIFT_STORAGE_DRIVER=none` disables LVMS |
| `keepalived` | Refreshes network facts; installs `keepalived` and `tcpdump`; the check script plus the app hooks in `/usr/libexec/keepalived/` (SELinux type `keepalived_unconfined_script_exec_t`); renders `keepalived.conf`; the handler **reloads** keepalived (with retries) | See section 2 |
| `gitops` | Enables `gitops-1.21` and installs `microshift-gitops` (a MicroShift restart when newly installed); waits for the Argo CD application controller | |
| `app` | Applies the per-node ConfigMaps (`store-peer`, `plc-peer`); the Argo CD repository secret from the deploy key (`no_log`); the AppProject `failover-ci` and the Applications (failover-probe, replicated-store, opcua-plc); waits for all three rollouts | `APP_DEPLOY_METHOD=direct` applies `apps/*` with `oc apply -k` instead |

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

### 1.4 Teardown: what is removed and what is kept

**Removed:**
- keepalived is stopped (which releases the VIP);
- `microshift-cleanup-data --all [--keep-images]`;
- leftover kubelet volume mounts are unmounted;
- TopoLVM LVs (UUID-named) are removed;
- packages are removed: `microshift*`, `openshift-clients`, `keepalived`;
- these files are deleted: `/etc/microshift`, `/var/lib/microshift`, the pull secret, `keepalived.conf` and the hook scripts, the Argo CD repository secret file, `/var/lib/kubelet`, `/root/.kube/config`.

**Kept:** the enabled repos, the VIP NIC profile, sysctls and kernel arguments, chrony configuration, the `/home` move, and (by default) the image cache.

## 2. keepalived

Rendered from `ansible/roles/keepalived/templates/keepalived.conf.j2`, per node. keepalived speaks VRRPv2 by default [RFC3768]; the new master announces the VIP with gratuitous ARPs [RFC5227], [RFC5798].

- **`global_defs`:** `enable_script_security`, `script_user root`.
- **`vrrp_script MicroShift_keepalived_check`:** `interval 2`, `timeout 1`, `fall 1`, `rise 1`. The script (`microshift_check.sh`) requires `systemctl is-active microshift`, and the router to answer on the node IP at port 80 (`curl` with a 0.3 s connect and 0.5 s total budget).
- **`vrrp_script app_role_sync`:** `interval 2`, `timeout 2`. It re-sends the last VRRP state to the store (30500) and the PLC (30485). It always exits 0 and is tracked with `weight 0`, so it never affects VRRP.
- **One `vrrp_instance` per active VIP:**
  - state MASTER or BACKUP, priority 100 or 99, `advert_int 1`;
  - VRRP adverts on the management NIC, sent unicast (`unicast_src_ip`, `unicast_peer`);
  - `track_interface` on the VIP NIC;
  - `virtual_ipaddress <vip>/32 dev <vip-nic>`;
  - `virtual_rules` / `virtual_routes` (table 224/225): replies sourced from the VIP leave through the VIP NIC;
  - `notify_master|backup|fault` → `app_role.sh <STATE>`, which writes `/run/keepalived-app-role` and PUTs the state to the store and the PLC.
- **Optional `virtual_server`** block (only when `keepalived_virtual_server` is true).

## 3. Workloads (`apps/`, synced by Argo CD)

All images come from **Red Hat Hardened Images** ([images.redhat.com](https://images.redhat.com/), `registry.access.redhat.com/hi/`, distroless: no shell). Every container runs non-root with `allowPrivilegeEscalation: false`, all capabilities dropped, the RuntimeDefault seccomp profile and a **read-only root filesystem** (an emptyDir provides `/tmp`). Per-node settings come from ConfigMaps that Ansible creates outside the synced path.

### 3.1 failover-probe

- nginx (`hi/nginx:1.30`) with our `nginx.conf` (ConfigMap `nginx-conf`: port 8080, root `/html`, pid and temp files in `/tmp`): serves `node=<nodeName>`. The init container (`hi/python:3.15`) writes the index with a Python one-liner.
- TCP responder (`hi/python:3.15`): port 9000, replies `node=<nodeName>`.
- Service: NodePort 30080 (HTTP) and 30400 (TCP); Route `failover-probe.apps.ci.local` on port 80.

### 3.2 replicated-store (`apps/replicated-store/src/server.py`, stdlib, `hi/python:3.15`)

- **Data:** `/data/log.jsonl` (append-only, fsync per write) and `/data/meta.json` (epoch). A record is `{seq, id, epoch, origin, ts, value}`.
- **API (port 8080, NodePort 30500):**

| Method | Behaviour |
|---|---|
| `POST /records {id, value}` | ACTIVE and not catching up only (otherwise 503). Idempotent on `id`. Append, then a synchronous push to the peer (300 ms); acknowledged even if the peer is down |
| `POST /replicate {records}` | Applies in order; a gap returns 409 with `last_seq`; the same `seq` with a different `id` counts as a conflict |
| `GET /records?since=&limit=` | Catch-up and verification |
| `GET /stats` | Role, epoch, `last_seq`, `ids_sha256`, `peer_acked_seq`, lag, conflicts, catch-up info |
| `PUT /role?source=notify\|sync` | VRRP state from keepalived; a `sync` arriving within 3 s of a `notify` is ignored |

- **Background replicator:** pushes the unacknowledged tail every 500 ms. **Promotion:** epoch + 1, then catch-up from the peer (gives up after two failed connections).

### 3.3 opcua-plc (`apps/opcua-plc/src/plc.py`, asyncua 2.1.0)

- **Images:** the `registry.access.redhat.com/hi/python:3.15-builder` init container runs `pip install --target /deps asyncua==2.1.0`; `registry.access.redhat.com/hi/python:3.15` (distroless) runs the PLC with `PYTHONPATH=/deps`.
- **Ports:** OPC-UA 4840 (NodePort 30484); role endpoint 8081 (NodePort 30485, `PUT /role`, `GET /status`).
- **State:** `/data/state.json` (counter, setpoint, epoch) and `/data/journal.jsonl` (setpoint journal), on an LVMS PVC.
- **Address space** (namespace `urn:1n1:plc`, string node IDs `PLC.<name>`):

| Node | Meaning |
|---|---|
| `Line1/Counter` (Int64) | Production counter; +1 every 100 ms while ACTIVE |
| `Line1/Temperature` (Double) | Simulated sine |
| `Line1/Setpoint` (Double), `Line1/Sequence` (Int64) | Last setpoint, journal length |
| `Status/Node`, `Status/Role`, `Status/Epoch`, `Status/Conflicts` | Own status |
| `Status/PeerRole`, `Status/PeerServiceLevel`, `Status/PeerLastSync` | Peer status, learned over OPC-UA |
| `Server/ServiceLevel` (standard, i=2267) | 255 active (Healthy), 100 standby (Degraded), 1 catching up (NoData) [OPCUA-P4-SL] |
| `Server/ServerRedundancy/RedundancySupport` | None (one VIP endpoint plus mirrored state is not OPC UA transparent redundancy; see [REFERENCES](REFERENCES.md#conformance-note-opc-ua-redundancy)) |

- **Methods (on `PLC`):**

| Method | Behaviour |
|---|---|
| `WriteSetpoint(Double) → Int64 seq` | ACTIVE only (otherwise `BadInvalidState`). Journal append (fsync), then a synchronous `Replicate` to the peer (300 ms). Idempotent on the value |
| `Replicate(String json) → String json` | Peer-facing: applies journal entries (epoch rule); a standby mirrors the counter, setpoint and epoch |
| `GetJournal(Int64 since) → String json` | Status plus up to 500 entries from `since` |

- **Replication loop:** the active PLC pushes every 100 ms, re-sending a 50-entry overlap behind the peer's acknowledged position.
- **Promotion:** catch-up through `GetJournal(len - 50)`; counter = max(own, peer).
- **Epoch rule:** on a divergence the higher epoch wins and the loser truncates its tail. Discarded entries show up in `status.discarded`. The same idea as terms or view numbers in replication protocols [DS4 §Fault tolerance], [RAFT].

## 4. Tests (`tools/run_tests.py`)

### 4.1 Groups

`static`, `failover`, `stateful`, `opcua`, `gitops`, `maintenance` and `links` run every time. `extras` runs nightly or with `--extras` (T12, T17). Each group catches its own exceptions and reports them as `ERR-<group>`.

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

RTO and RPO follow NIST SP 800-34's definitions [NIST-800-34], measured from the client's side. Reference keys in brackets point to [REFERENCES.md](REFERENCES.md).

### 4.3 Catalogue

| ID | Claim (KCS 7127121) | Trigger | Pass criteria |
|---|---|---|---|
| T01 | Keepalived from the Red Hat distribution | – | Vendor Red Hat, AppStream repo |
| T02 | MicroShift doesn't cluster | – | One node per instance |
| T03 | Primary 100, backup 99, 2 s check, VIP on Node 01 | – | Rendered config and VIP holder |
| T04 | Failing check → FAULT | `systemctl stop microshift` | FAULT within 2 × interval + 1 s |
| T05 / T06 | ~3 s for web / NodePort | same | Downtime ≤ 5 s (`FAILOVER_THRESHOLD_S`) |
| T07 | Backup takes the VIP, sends gratuitous ARPs | same | MASTER on Node 02, gratuitous ARP in the journal or tcpdump |
| T08 | Transparent failback | `systemctl start microshift` | VIP back, downtime ≤ 5 s |
| T09 / T09b | GitOps keeps nodes consistent | delete a deployment on Node 02 | Synced/Healthy at the same revision; self-heal |
| T10 | Maintenance on both nodes = outage | simultaneous restart | Both nodes went through FAULT |
| T11 | Article links resolve | – | Local copy only; 401/403/429 count as not verifiable |
| T12 | (extra) keepalived stop, VIP NIC link loss | – | Informational |
| T13–T16 | Store: replication, failover, failback catch-up, PVC persistence | stop/start MicroShift, delete the pod | 0 lost, 0 duplicates, single ACTIVE, catch-up before serving |
| T17 | (extra) store replication link cut | iptables 20 s | Informational |
| T18 | OPC-UA planned failover | stop MicroShift | RTO ≤ 10 s (`OPCUA_RTO_LIMIT_S`), RPO 0, 0 writes lost |
| T19 | OPC-UA planned failback | start MicroShift | Outage ≤ 10 s, RPO 0, journals converged |
| T20 | OPC-UA node loss (crash-like) | on Node 01, atomically: VIP NIC down plus VRRP and replication cut, 20 s | RTO ≤ 10 s; RPO reported |
| T21 | OPC-UA replication link cut | port 30484 dropped between the nodes for 20 s | Informational: lag, convergence |

Every disruption goes through `disruption()` and `record_event()`, which collect the probe samples, both nodes' keepalived journals and the store/PLC status lines.

## 5. Reports

| Output | Content |
|---|---|
| `results/results.json` (redacted) | Run metadata, environment versions, `tests[]` (`id, title, claim, doc, doc_url, status, value, unit, threshold, details, evidence, group, duration_s`), `timelines`, `logs`, `store`, `opcua` |
| `results/junit.xml` | One suite per group, one testcase per ID; values in `<properties>`, details and evidence in `<system-out>` |
| Job summary | Markdown table on the Actions run page |
| Evidence files | Probe CSVs, keepalived journals per event, gratuitous-ARP captures, rendered `keepalived.conf` |
| `site/data/index.json` | One summary per run (verdict, counts, per-target downtime, per-test status and value, store/OPC-UA metrics) plus test titles; last 500 runs |
| `site/data/runs/<id>.json` | Full results per run (the deep dive) |

Unredacted copies stay on the runner in `RAW_EVIDENCE_DIR/<run_id>/`.

## 6. CI workflow (`.github/workflows/validate.yml`)

| Job | Condition | What it does |
|---|---|---|
| `lint` | Not a fork PR | Secret scan, toolchain, yamllint, ansible-lint, Python syntax |
| `deploy` | after lint | Masks identifiers; optional `teardown_before`; `site.yml` with per-task timing |
| `test` | after deploy | `run_tests.py` (`--extras` nightly or on request); uploads results and JUnit |
| `publish` | not a PR | Adds the run to `gh-pages` (re-published as a single commit), copies the site to the lab dashboard directory, uploads `dashboard-<run_id>` |
| `teardown` | always, unless a dispatch sets `teardown_after=false` | `teardown.yml` |
| `next` | not cancelled; lint passed; `main`; `CONTINUOUS_RUNS` ≠ `false` | Dispatches the next run with `GITHUB_TOKEN` |

**Triggers:** push to `main` (paths filter), same-repo PRs, `*/20 * * * *` (fallback), `10 3 * * *` (nightly extras), manual dispatch (inputs: `microshift_version`, `teardown_before`, `teardown_after`, `run_extras`, `keepalived_virtual_server`). Concurrency group `ushift-lab`, never cancelling a run in progress.

## 7. Redaction and secrets

- `run_tests.py` replaces, in results, evidence and console output:
  - node names, FQDNs and short names → `node01` / `node02`;
  - the domain → `<domain>`;
  - node IPs → `<nodeXX-ip>`, the gateway → `<gateway>`, VIPs → `<vip1>` / `<vip2>`;
  - other private IPs → `<ip>`, MACs → `<mac>`.
- The workflow masks the secrets and the resolved node IPs, short names and domain in logs.
- `tools/secret_scan.py` (CI and `.githooks/pre-commit`) blocks registry auth blobs, GitHub tokens, private keys, JWT-like tokens and OCM/registry service-account tokens.

## 8. Ports

| Port | Where | Purpose |
|---|---|---|
| VRRP (IP protocol 112) | Management NIC, unicast | keepalived adverts |
| 80 | VIP / node | Route (failover-probe) |
| 30080, 30400 | VIP / node | failover-probe HTTP, TCP |
| 30500 | VIP (clients), node IP (peer) | replicated-store API and replication |
| 30484 | VIP (clients), node IP (peer) | OPC-UA PLC, client and replication |
| 30485 | Node IP (local hooks) | PLC role endpoint |
| 8008 | Bastion | Lab dashboard (httpd) |
