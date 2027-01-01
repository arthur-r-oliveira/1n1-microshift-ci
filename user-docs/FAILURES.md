# Failures observed and how they were resolved

Every failure seen while building and validating the 1+1 MicroShift CI, newest first within each group: what it looked like, how it was found, the root cause, the fix, and how a regression would be caught. Lab identifiers are left out. Review notes for the article itself live in `tools/findings.json` (shown on the dashboard under "Doc findings"); this page also covers the test workloads, the tooling and the lab.

Status: **fixed** (with the guard that catches a regression), **open**, or **by design**.

## Summary

| # | Area | Failure | Status |
|---|---|---|---|
| 1 | OPC-UA PLC | Old PLC keeps serving after a planned failover; T18 RTO about 6 s | open (gate 10 s) |
| 2 | Store | Logs stay diverged after a split (same length, different content) | fixed |
| 3 | Store, PLC | A standby keeps a tail the active never had | fixed |
| 4 | Store, PLC | Single-writer journals never converge when the VIP holder has the lower epoch | fixed |
| 5 | Store, PLC | Loaders stop at the other mode's records after a mode switch | fixed |
| 6 | Test runner | T24 crashed (`'list' object has no attribute 'items'`) | fixed |
| 7 | CI | The `*/20` cron fallback still fires while continuous runs are paused | by design (documented) |
| 8 | Local tooling | `pkill -f` matched its own shell during local tests | fixed (tooling) |
| 9 | Store, PLC | Both instances ACTIVE at once | fixed |
| 10 | Store, PLC | Journals diverged after a node loss | fixed |
| 11 | Lab | Node clocks drifted 2 s apart | fixed |
| 12 | keepalived | keepalived sent SIGTERM to PID 1 on restart | fixed (workaround) |
| 13 | Ansible | `keepalived_virtual_server: "false"` rendered the LVS block | fixed |
| 14 | Teardown | Logical volumes couldn't be removed | fixed |
| 15 | CI | Teardown skipped on push-triggered runs | fixed |
| 16 | MicroShift | OVN-Kubernetes crash-looped with IPv6 disabled by kernel argument | fixed |
| 17 | GitOps | Argo CD couldn't read the private repository | fixed |
| 18 | CI | GitHub cron didn't fire every 20 minutes | fixed (chaining) |
| 19 | OPC-UA PLC | A PLC failure on the active node isn't detected | by design (finding) |
| 20 | Split brain | Both nodes claim the VIP during a split | by design (lab artifact) |
| 21 | Test runner | T20 "node loss" was a graceful handoff | fixed |
| 22 | Test runner | T05/T06 gated on downtime that Node 01's pods hide | fixed |
| 23 | Test runner | T04 passed on any FAULT, whatever caused it | fixed |
| 24 | Doc findings | LVS timing finding rested on five unrecorded runs | withdrawn, re-test pending |
| 25 | Store, PLC | After a heal the split-promoted side could overwrite the VIP holder's writes; discards double-counted | fixed |
| 26 | Deploy | `router-default exceeded its progress deadline`: 3 runs stopped at deploy on 26 Oct, cause not captured | open (diagnostics added) |
| 27 | Dashboard | Pass rates looked worse and better than they were: red "Fail 99%" badges, runs that stopped early missing, old and new test definitions mixed | fixed |
| 28 | Test runner | T09/T09b failed without saying what diverged; run #212's Node 02 failure left no evidence | fixed (evidence), cause of #212 open |
| 29 | Storage | `storage.yml` couldn't create the `apps` VG on the local KVM lab: no `pvs` | fixed |
| 30 | Ansible | The CPU-pinning handler failed on fresh nodes: `try-restart keepalived` returns 5 before keepalived is installed | fixed |
| 31 | Test runner | T25a: the leak hit .NET's own heap limit (`OutOfMemoryException`), not the kernel's OOM kill; the full heap then made T25c fail too | fixed |
| 32 | Test runner | T25c missed a real eviction: on Kubernetes 1.35 the evicted pod ends `Succeeded`, not `Failed/Evicted` | fixed |
| 33 | OPC-UA PLC | Islands: two setpoints from one node in the same millisecond tied in last-write-wins; the earlier value could stick | fixed |
| 34 | CI | First CI run on the KVM runner: ssh couldn't resolve the node aliases; the runner ignored its `.path` | fixed |
| 35 | CI | Artifact storage quota full: publish stopped at "Upload dashboard", then run #1139 published a stub although its tests passed | fixed (results handed over on the runner) |
| 36 | Unit tests | `test_plc_split_brain[islands-4-4]` failed now and then: node02's island production not counted | fixed |
| 37 | Lab | A local KVM deploy and test overlapped CI runs #36–#37 on the same nodes: old PLC code came back, MicroShift stopped mid-T26, run #37 published a failure | fixed (lab.sh refuses while a CI job runs) |
| 38 | Lab / T26 | First clean T26 runs: write gaps of 1.1–2.0 s and wrong conflict counts, from four causes (frozen VM's clock, carrier loss, islands promotion stop, runner windows) | fixed |
| 39 | Test runner / T27 | T27c expected a MASTER/MASTER split of the shadow VRRP instance; the double-LAN cut put it into FAULT on both nodes instead | fixed (expectation) |
| 40 | Unit tests / T26 | `test_replication_cut_only_keeps_one_writer` failed on a GitHub-hosted lint runner (1 setpoint conflict, expected 0): start-up writes to the home node raced the peer cut | fixed |
| 41 | Test runner / T26 | Single-writer runs always reported "converged False" for T26b–d: the check needed a version vector, which only islands mode reports | fixed |
| 42 | Lab tooling | Local deploy from the new `lab.yml` wrote a 1-byte pull secret on both nodes: the `.env` parser stopped at the JSON's first double quote | fixed |
| 43 | Networking | `nmstatectl service` exits 0 when a state file fails to apply, so restarting `nmstate.service` reported success for a bad file | fixed (checksum of the `.applied` copy) |
| 44 | Lab tooling | The rewritten env file lost `PRP_IF_A`, `PRP_IF_B` and `PRP_NET`: PRP gives its second port the first port's MAC, so a lookup by current MAC missed it | fixed |

## Replication and application behaviour

### 1. Old PLC keeps serving after a planned failover (open)

- **Symptom:** T18 (planned failover) RTO 5.96–6.73 s in local lab runs. It hasn't appeared in CI: over 120 CI runs T18 RTO was 1.58–3.58 s. The client-visible outage stayed at 1.6–1.9 s. Seen in both replication modes.
- **Found by:** the lab runs of this MVP, with the RTO gate briefly tightened to 5 s.
- **What happens:** after `systemctl stop microshift` on Node 01, the old PLC stays ACTIVE. It keeps its OPC-UA sessions and acknowledges setpoint writes for about 3.7 s after the trigger (4.8 s before the role lease existed). Meanwhile Node 02 is already active. The client only moves when the old session goes quiet.
- **Root cause:** not found yet. The old PLC never got keepalived's FAULT notification. A controlled measurement during a MicroShift stop showed the role endpoint (NodePort 30485) answering throughout, and the PLC demoted within 0.1 s. In all 12 earlier CI runs FAULT came within 0.93 s of the trigger; in the failing lab runs it came at about 1.4 s.
- **Mitigation in place:**
  - a 3 s role lease, renewed by keepalived's MASTER messages; without a renewal the PLC steps down by itself;
  - the hooks notify the PLC before the store.
- **Gate:** `OPCUA_RTO_LIMIT_S` stays at 10 s until the root cause is known. Doc finding added.
- **Next steps:**
  - reproduce T18 while recording the PLC's own role log (`oc logs` of the old pod, or `crictl logs` once MicroShift is stopping);
  - log the notify hook's curl result.

### 2. Store logs stayed diverged after a split (fixed)

- **Symptom:** T24 in single-writer mode: store logs not identical after the heal, 65 acknowledged records lost, 0 reported as discarded. Node 02 counted 65 conflicts but never resolved them.
- **Root cause:** the active took the standby's `last_seq` as proof that both held the same records. After a split both logs had the same length and different content, so nothing was ever re-sent. The PLC was only saved by its 50-entry re-send overlap, which a longer split would also have defeated.
- **Fix:**
  - every push now carries `prev`, the seq and id of the record just before the batch;
  - on a mismatch the receiver answers "diverged", and the sender backs off (50, 100, 200 …) until the prefix matches, where the standby-defers rule (item 4) resolves the conflict;
  - the active pushes every 500 ms even when there is nothing new.
- **Guard:** `tests/test_split_local.py`, case `single-writer` with 60 writes per side (store) and 55 per side (PLC), deeper than any fixed overlap; T24 on the lab.

### 3. A standby kept a tail the active never had (fixed)

- **Symptom:** found by reasoning about item 2, then reproduced on localhost. If only the standby wrote during a split, there is no conflicting sequence number, so its extra records survive the heal and the two logs differ.
- **Fix:** pushes carry the active's `last_seq`; a standby truncates anything beyond it and reports those records as discarded.
- **Guard:** `tests/test_split_local.py`, cases `single-writer` with 0 writes on Node 01 and 12 (store) or 6 (PLC) on Node 02.

### 4. Single-writer journals never converged after a split (fixed)

- **Symptom:** in a localhost split test, both PLCs ended with 11 entries each and different contents, and stayed that way.
- **Root cause:**
  - during the split Node 02 promotes itself and gets a higher epoch, while Node 01 stays ACTIVE at the lower epoch;
  - after the heal Node 02 is a standby again, but its split-time entries still win by the "higher epoch wins" rule, and a standby never pushes;
  - so Node 01 never truncated, and nobody moved.
- **Fix:** a standby that receives entries from the current ACTIVE always defers to it. The epoch rule then still applied while both were active, and during catch-up; item 25 removed the first case.
- **Guard:**
  - `test_single_writer_standby_defers_to_active_after_split` (PLC);
  - `test_standby_defers_to_active_after_split` (store);
  - the localhost split tests; T24.

### 5. Loaders broke after a replication-mode switch (fixed)

- **Symptom:** after switching the lab from islands to single-writer in place (same PVCs):
  - the PLC crash-looped with `KeyError: 'seq'`;
  - after the first fix, both stores started empty;
  - one PLC came back with an empty journal (T22 failed).
- **Root cause:** each loader stopped at the first record written in the other mode. A store that had loaded nothing then refilled itself through catch-up, which left a duplicated copy of its records in the file.
- **Fix:** the loaders skip records of the other mode and stop only at a torn tail or a gap.
- **Guard:**
  - `test_mode_switch_ignores_the_other_modes_journal` (PLC);
  - `test_mode_switch_ignores_the_other_modes_records` (store).

CI installs fresh every run, so CI was never affected.

### 9. Both stores (and PLCs) ACTIVE at once (fixed, earlier)

- **Symptom:** both instances reported ACTIVE in steady state.
- **Root cause:** the applications asked the VIP who was serving. OVN-Kubernetes answered a pod's request to the VIP locally, so each node saw itself.
- **Fix:** the role comes only from keepalived: notify hooks plus a sync hook every 2 s (`weight 0`, always exits 0).
- **Guard:** T14 and T24 check for a single ACTIVE.

### 10. Journals diverged after a node loss (fixed, earlier)

- **Symptom:** after T20 (node loss) the PLC journals differed.
- **Fix:** epochs per promotion, "higher epoch wins" with the loser's tail discarded and reported; a 50-entry overlap on re-send; the convergence check pauses writes so in-flight entries don't count as divergence. Later refined by items 2 to 4.
- **Guard:** T19, T20, T21.

## Measurement defects found in review

### 21. T20 "node loss" was a graceful handoff (fixed)

- **Symptom:** T20 RTO of 1.1–1.4 s over 120 runs, where an unplanned loss should cost the VRRP master-down interval, 3 × `advert_int` + (256 − 99)/256 ≈ 3.6 s.
- **Root cause:** the isolation took the VIP NIC down before inserting the iptables rules that drop VRRP. keepalived saw the link drop, entered FAULT and sent a priority-0 advert that still reached Node 02 (`sent 0 priority` → `Backup received priority 0 advertisement`), so Node 02 took over after the skew time alone.
- **Fix:** the VRRP and replication cut goes in first, then the link goes down. The test is renamed "silent node loss".
- **Guard:** T20's keepalived journal on Node 02 must show no priority-0 advert.
- **Confirmed** in the first 19 runs after the fix (26 Oct 2026): no priority-0 advert in any run, Node 02 MASTER 2.65–3.58 s after the cut (the 3.61 s master-down interval counted from the last advert), web service down 2.8–3.7 s, OPC-UA RTO 2.98–4.70 s.

### 22. T05/T06 gated on downtime that Node 01's pods hide (fixed)

- **Symptom:** client downtime 0.7–0.9 s in nearly every run, against the time to Node 02's first answer of 1.0–5.2 s (median 1.9 s).
- **Root cause:** `systemctl stop microshift` leaves the pods running under CRI-O, so Node 01 keeps answering until the VIP moves. Downtime measures the VIP move, not the failover. The 5 s gate also couldn't separate the article's ~3 s from 4.9 s.
- **Fix:** T05/T06 gate on the first answer from Node 02, at 4 s (`FAILOVER_THRESHOLD_S`); downtime is reported in the details.

### 23. T04 passed on any FAULT (fixed)

- **Root cause:** T04 looked for the check script's failure in the journal but didn't require it, so a FAULT from a link or `track_interface` event would also pass.
- **Fix:** T04 passes only when the script's failure precedes the FAULT.

### 24. LVS timing finding rested on five unrecorded runs (withdrawn)

- **Symptom:** the doc finding said the `virtual_server`/`real_server` block slows failover (FAULT 1.5–1.9 s, Node 02 after 2.4–5.2 s) against 0.03 s and 0.9–1.0 s without it.
- **Root cause:** the figures came from five runs on 23 Oct. Over 133 runs without the block, FAULT spans 0.02–1.96 s (the 2 s check interval), and the time from FAULT to Node 02 answering is 0.9–1.0 s except in two runs, which also had a 220 ms client round trip against 0.6 ms in every later run. Which runs rendered the block was never recorded (#13).
- **Fix:** the timing claim is withdrawn from `tools/findings.json`. T03 now records whether the rendered `keepalived.conf` contains `virtual_server`, and a hash of each node's config, in every result.
- **Next step:** an interleaved comparison, 20 or more runs each way, same client.

### 25. After a heal the split-promoted side could overwrite the VIP holder's writes (fixed)

- **Symptom:** the localhost split test failed about once in ten runs: the store on Node 02 reported 16 discarded writes for 8 lost. The logs showed it was Node 01 that lost its own 8 acknowledged writes, although it kept the VIP.
- **Found by:** making the unit tests robust for GitHub-hosted runners (fixed sleeps replaced by waits), then looping them.
- **Root cause:**
  - for a moment after the heal both sides are still ACTIVE, and Node 02 holds the higher epoch (it promoted itself during the split);
  - "higher epoch wins while both are active" let Node 02's push overwrite Node 01's history before VRRP demoted Node 02;
  - Node 02 then flip-flopped on in-flight pushes and counted each dropped tail again, including entries that weren't its own.
- **Fix:**
  - an ACTIVE never yields to another ACTIVE; whoever VRRP demotes defers once it is a standby, so the VIP holder's history always wins;
  - a node reports only writes it acknowledged itself, once each, and un-counts a write it adopts back;
  - island writes that don't conflict with anything may still reach the VIP holder in that window and survive. That loses nothing; the tests accept it.
- **Why the tests missed it:** T24 and the localhost tests compared counts (lost = discarded), and with equal write counts on both sides the wrong side losing looked the same. T24 claimed "converged on node01's history" but only checked that the logs were identical.
- **Guard:**
  - `test_active_never_yields_to_another_active` and `test_discards_count_own_writes_once` (store), `test_single_writer_active_never_yields_to_another_active` (PLC);
  - the localhost split tests check that every Node 01 write survives and that Node 02's reported discards equal its lost writes;
  - T24 fails in single-writer mode if any segment A write (sent to Node 01) is lost.

## Test runner and tooling

### 36. Islands split test: node02's production sometimes not counted (fixed)

**Symptom:** `tests/test_split_local.py::test_plc_split_brain[islands-4-4]` failed with `KeyError: 'node02'` at the check that node02's island production was counted: 2 failures in about 60 local runs on 20 Dec 2026, while the client-failover tests were being added (the old and new `plc.py` each passed 20 runs in a row, so the rate is too low to blame either).

**Root cause:** the test healed the split right after node02's writes. node02 counts production on its 100 ms process tick while ACTIVE; on a loaded machine the heal could come before its first tick, so there was nothing to count. A fixed-timing assumption in the test, not a replication defect.

**Fix:** in islands mode the test waits until node02 reports its own count (`wait_for`) before healing.

**Guard:** the test itself; no fixed sleeps in the localhost tests (CLAUDE.md).

### 6. T24 crashed (fixed)

`record_event()` takes a summary dict, and T24 passed a list. The group crashed as `ERR-splitbrain`. The call now has no summary, and runs after the heal so the event's journals cover both the split and the heal.

### 8. `pkill -f` matched its own shell (fixed, local tooling only)

Local test scripts killed leftovers with `pkill -f "src/plc.py"`. The calling shell's command line contained the same text, so the shell killed itself (exit 144). Bracket patterns (`pkill -f "[s]rc/plc.py"`) avoid the self-match. The pytest suite now starts and stops its own processes instead.

### 27. Dashboard pass rates misread the runs (fixed)

- **Symptom:** on 26 Oct the overview showed tests that failed once in 191 runs as a red **"✕ Fail 99%"**, and a pass rate of "98%, 4 failed" that left out several failed runs. Medians such as T20's 1.32 s didn't match the current test, which measures about 3.7 s.
- **Root causes:**
  - the badge was red and labelled "Fail" whenever a test had any failure;
  - the `publish` job needed the `test` job, so runs that stopped at lint or deploy were never published (#201, #216, #221, #226 among runs #200–#233);
  - medians mixed runs from before and after `7b659e8`, which changed what T04, T05, T06, T20 and T24 measure.
- **Fix:**
  - pass-rate badges are green only without failures, yellow for occasional ones, and red when the latest run failed or fewer than 90 % passed. The count is shown ("1 of 46 not passed");
  - `publish` now runs for every run of `main` that wasn't cancelled. A run without results gets a stub (verdict `error`, the stage that failed), drawn as its own cell colour and counted against the pass rate;
  - `tools/test_versions.json` names the commit where each test-definition version starts. `publish.py` stamps every run with its version from git ancestry, backfilling older runs, and the overview defaults to the current version. Five runs from before the repository was recreated have no known commit and stay unversioned.
- **Guard:** `tests/test_publish.py` (stub, versions, badges).

### 28. T09/T09b failed without evidence of what diverged (fixed, cause of #212 open)

- **Symptom:** T09 failed in runs #50 (24 Oct) and #212 (26 Oct) with one node "OutOfSync Healthy" at the same Git revision as the other. The test recorded only the application's status: no resource, no Argo CD message. In #212 T09b also failed ("not restored in 300 s"), and T05/T06 show Node 02 never answered (119.5 s of client downtime). So Node 02 was unhealthy for the whole run, and nothing recorded why. #50 also had every failover group crash with "baseline not reached".
- **Fix:** on failure, T09 adds the out-of-sync resources (kind, namespace, name, sync and health status), Argo CD's conditions and its last operation message for each node that isn't Synced/Healthy. T09b adds the same for Node 02, plus the workload's objects and recent events.
- **Open:** why Node 02 failed in #212. The next occurrence will carry the evidence.

## CI and lab

### 26. Deploy stopped: `router-default exceeded its progress deadline` (open)

- **Symptom:** runs #216, #221 and #226 (26 Oct, `527f43c`) stopped in the deploy job on both nodes: `oc rollout status deployment/router-default` reported `exceeded its progress deadline` after 30 retries. That's 3 of about 28 runs that day. Teardown worked, and the next runs passed. All three started before any pull-secret change.
- **Evidence:** none beyond the message. The task didn't capture pod status or events, and the runs weren't published (item 27).
- **Change:** when the router or DNS wait fails, the `microshift` role now dumps:
  - all pods;
  - `describe` and events for `openshift-ingress` and `openshift-dns`;
  - the node conditions;
  - the ingress/DNS images in CRI-O;
  - MicroShift's recent errors.

  It then fails as before, and the run is published as stopped at deploy.
- **Open:** root cause. Candidates to check against the next dump: slow or failed image pull, the router's readiness probe, or OVN on a node still settling.

### 29. `storage.yml` couldn't create the `apps` VG: no LVM tools (fixed)

**Symptom:** the first deploy on the local KVM lab (19 Nov 2026) stopped at "Create the apps VG on the second disk" on both nodes: `Failed to find required executable "pvs"`. The blank-disk checks before it had passed.

**Root cause:** the RHEL 9.8 KVM guest image has no LVM on its root disk, so `lvm2` isn't installed. The CI lab nodes have their root on VG `rhel`, so `lvm2` was always there and the gap never showed.

**Fix:** `storage.yml` installs `lvm2` on package-mode hosts before touching any disk; `bootc/Containerfile` installs it in the image.

**Guard:** the local KVM lab (`lab/kvm/lab.sh`) starts from the LVM-less guest image, so every local deploy exercises this path.

### 30. CPU-pinning handler failed on fresh nodes (fixed)

**Symptom:** the second local KVM deploy (19 Nov 2026) stopped in the `microshift` role on both nodes: `systemctl try-restart keepalived` → rc 5, "Unit keepalived.service not found".

**Root cause:** the `CPUAffinity` drop-ins notify a keepalived restart, but on a fresh node the `keepalived` role, which installs it, runs later. `try-restart` skips stopped units but still fails when the unit doesn't exist.

**Fix:** the handler accepts rc 5 (`failed_when: rc not in [0, 5]`).

**Guard:** every deploy on a fresh node (the CI lab tears down after each run, and the local KVM lab) runs this handler before keepalived is installed.

### 31. T25a: leak ended in .NET's `OutOfMemoryException`, not an OOM kill (fixed)

**Symptom:** first T25 run on the local KVM lab (19 Nov 2026, run `local-20261119162059`): T25a "no OOMKilled within 90s", then T25c "not evicted within 150s" with `/var` unchanged. T25b and T25d passed.

**Root cause:** with `DOTNET_GCHeapHardLimitPercent=0x64` the GC still enforced its own heap ceiling. At about 281 MB it threw `OutOfMemoryException`; Kestrel caught it as a failed request and the process kept running with a full heap. A local podman check of the same setting had been OOM-killed. The outcome depends on runtime overhead, and a single local observation had been taken as settled. The disk fill then ran in the same pod: its first 1 MiB allocation failed, so nothing was written (the pod's `/tmp` emptyDir stayed at 0 bytes) and nothing was logged.

**Fix:** `DOTNET_GCHeapHardLimit=0x40000000` (1 GiB, above the 384Mi limit): the kernel's cgroup OOM kill is the only possible end. Checked on Node 01: OOMKilled, exit 137, 7 s after the trigger. T25 now starts each phase from a new pod (`fresh_buggy_pod`).

**Guard:** `test_deployment_hardening` asserts the GC limit is above the container limit; T25a gates on `OOMKilled`.

### 32. T25c missed a real eviction (fixed)

**Symptom:** second T25 run on the local KVM lab (19 Nov 2026): T25c "not evicted within 150s". The kubelet had evicted the pod about 60 s after the fill started: Event `Evicted`, `Usage of EmptyDir volume "tmp" exceeds the limit "256Mi"`.

**Root cause:** T25c looked for a pod with phase `Failed` and reason `Evicted`. On Kubernetes 1.35 (MicroShift 4.22), the evicted .NET process exits 0 on SIGTERM, and the pod ends as phase `Succeeded` with no reason. Only the Event records the eviction.

**Fix:** T25c reads the namespace's `Evicted` Events since the trigger (`eviction_messages`) and reports the kubelet's message. The cleanup deletes every pod that isn't Running.

**Guard:** `test_eviction_messages_from_events`.

### 7. The cron fallback runs while continuous runs are paused (by design)

`CONTINUOUS_RUNS=false` stops the chained `next` job only. The `*/20 * * * *` schedule still starts runs, and those tear the lab down at the end. A scheduled run did run while continuous runs were paused for the local lab tests of this MVP, and one can start in the middle of a local test. Before testing locally for a long time, also disable the workflow (`gh workflow disable validate.yml`) and enable it again afterwards. See [OPERATIONS.md](OPERATIONS.md).

### 11. Node clocks drifted 2 s apart (fixed)

Cross-node timings in the logs were off by seconds: the lab blocks the public NTP pool. The `timesync` role points chrony at `NTP_SERVERS`, and the deploy fails if the clock isn't synchronized.

### 12. keepalived sent SIGTERM to PID 1 on restart (fixed, workaround)

Once in CI, a keepalived restart with scripts in flight made it signal PID 1; systemd re-executed and dropped D-Bus. The handler now reloads (SIGHUP) instead of restarting, and the scripts use short curl timeouts. Doc finding filed.

### 13. LVS block rendered although disabled (fixed)

`keepalived_virtual_server` arrived as the string `"false"`, which is truthy in Jinja. Fixed with `| bool`.

### 14. Teardown couldn't remove logical volumes (fixed)

kubelet volume mounts were still active after `microshift-cleanup-data`. Teardown unmounts `/var/lib/kubelet/*` first.

### 15. Teardown skipped on push-triggered runs (fixed)

The job condition used a dispatch input, which is null on push and coerced to false. The condition now treats non-dispatch events as "always tear down".

### 16. OVN-Kubernetes crash-looped (fixed)

`ipv6.disable=1` on the kernel command line removes `/proc/sys/net/ipv6`, which OVN-Kubernetes needs. IPv6 is now disabled with sysctls, and the `microshift` role removes the kernel argument (rebooting if it was set).

### 17. Argo CD couldn't read the private repository (fixed)

Applications showed `Unknown`. Argo CD now uses a read-only deploy key over SSH.

### 18. GitHub cron didn't fire every 20 minutes (fixed)

Scheduled runs were skipped or late. Each run now dispatches the next one (`next` job, `GITHUB_TOKEN`); the cron stays as a fallback.

### 33. PLC last-write-wins tied on same-millisecond writes (fixed)

**Symptom:** `test_split_local.py::test_plc_split_brain[islands-4-4]` failed about 1 run in 8 on 20 Nov 2026 (`assert 2002.0 == 2003.0`): after the merge, node02's next-to-last setpoint won over its last one. It predates the layered-defense work; it showed up while running the suite repeatedly before a merge.

**Root cause:** islands entries carry `ts` rounded to milliseconds, and `lww_newer` compared `(ts, origin)`. Two setpoints written by one node within the same millisecond compared equal, so the later one didn't replace the earlier. On the lab, writes come once a second, so it needs a burst to show; the localhost test writes in a tight loop. The store already ordered by `(ts, origin, oseq)`.

**Fix:** `lww_newer` compares `(ts, origin, oseq)`; `oseq` is the origin's own write order.

**Guard:** `test_lww_same_millisecond_same_origin`; `test_split_local` passed 20 runs in a row afterwards.

### 34. KVM runner: ssh couldn't resolve the node aliases (fixed)

**Symptom:** run #1135 (20 Nov 2026), the first on the KVM runner: deploy and teardown failed in under a second, "Could not resolve hostname" for both nodes.

**Root cause:** the nodes are SSH-config aliases (`ushift-node01`), known only to the lab `ssh` wrapper. `lab.sh runner` put the wrapper on PATH through the runner's `.path` file, but `run.sh` started from a systemd unit ignores `.path` and inherits systemd's minimal PATH.

**Fix:** the user unit sets `Environment=PATH=` with the wrappers first. Checked: a clean environment with that PATH reaches both nodes with `ansible -m ping`.

**Guard:** every CI run on the KVM runner starts by reaching the nodes (mask step, then deploy).

### 35. Publish stopped at "Upload dashboard": artifact quota full (fixed)

**Symptom:** run #1135: publish failed with "Artifact storage quota has been hit", before "Push gh-pages".

**Root cause:** artifacts from more than 1100 runs, kept 30 days. The dashboard artifact copies what `gh-pages` already holds.

**Fix:** "Upload dashboard" is `continue-on-error`; all artifacts are kept 14 days. The 563 failed or cancelled runs deleted on 19–20 Nov free their artifacts once GitHub recalculates usage (every 6–12 h).

The same quota then broke run #1139 one step earlier: its tests passed (verdict pass, 0 failures), but "Upload evidence" failed, so publish couldn't download the results and published a stub. Its results were rebuilt from the runner's raw evidence with the lab's redaction rules, checked with `publish.leaks`, and republished. Second fix: the test job keeps the redacted `results.json` in `~/1n1-ci-results/<run_id>` on the runner, and publish, which runs on the same runner, uses that copy when the artifact is missing. Evidence and JUnit uploads are `continue-on-error`.

Root cause in numbers (20 Nov): 1707 artifacts, 4.22 GB, of which the `dashboard-*` artifacts were 4.18 GB (569 × about 7 MB, each a full copy of the site gh-pages already holds). They were deleted, and the workflow no longer uploads the dashboard. `results-*` (37.5 MB) and `junit-*` (2.2 MB) stay.

**Guard:** neither the gh-pages push nor the published results depend on artifact storage, and the largest artifact is gone.

### 37. Local lab work overlapped CI runs on the same nodes (fixed)

**Symptom:** on 19 Dec 2026, while T26 was being brought up on the KVM lab with `lab.sh deploy` and `lab.sh test`:
- After a direct deploy, the PLC still ran the previous `plc.py` (STANDBY ServiceLevel 100 in islands mode, where the new code reports 200). The deployment used the old `plc-app` ConfigMap, and Argo CD Applications were present.
- In the local test, T26c failed: during a replication-only cut, client B wrote 208 times to node 02 (78 setpoint conflicts).
- Afterwards, MicroShift had been removed from both nodes.

**Root cause:** CI wasn't idle. `CONTINUOUS_RUNS` was set to false at 23:21 UTC, but run #36 had started before that. GitHub fixes the `vars` context when a run starts, so #36's `next` job still queued run #37 (23:38–23:59 UTC). Both runs deployed through Argo CD from `main`, which brought back the old code over the local direct deploy. Run #37's tests stopped MicroShift on both nodes during the local T26: keepalived went to FAULT on both, both PLCs dropped to STANDBY (ServiceLevel 200 each), and the tie sent each client to its own island's node. Run #37's teardown then removed the stack. Run #37's own results (verdict fail, published) are just as invalid: the local deploy and tests ran during them.

**Fix:**
- `lab.sh deploy`, `test` and `down` refuse to start while a job runs on this host's runner (a `Runner.Worker` process); `LAB_FORCE=1` overrides.
- Pausing CI means setting `CONTINUOUS_RUNS=false` **and** cancelling the run in flight (OPERATIONS.md §7).
- The direct deploy also removes Argo CD Applications left on a node, so switching from `argocd` to `direct` sticks. They carry no finalizer, so the running workloads stay.
- The local T26 results of that night are discarded; T26 is re-run on an idle lab.

**Guard:** `no_ci_job` in `lab/kvm/lab.sh`. The reverse direction (CI starting during a local run) has no lock: pause CI first.

### 38. T26 write gaps above 1 s on the KVM lab (fixed)

**Symptom:** the first T26 runs on an idle lab (20 Dec 2026, islands mode) failed T26a and T26d:
- T26a: island A's longest write gap was 1.115 s after node 01 froze; island B's 1.12 s.
- T26d: island B's longest gap was 1.96 s, then 1.42 s in the next run.
- T26d reported 0 setpoint conflicts although both islands wrote throughout.

T20 also reported "node02 MASTER 16.65 s after the cut", which is impossible with a 3.6 s master-down interval.

**Root causes (from the client event logs and node journals):**
1. **Frozen VM.** T26a first simulated node loss with `virsh suspend`, which stops node 01's clock. After `resume`, it was 20 s behind, and chrony marked all sources "too variable" and never stepped: `makestep 1.0 3` allows a step only in its first three updates. Node journal timestamps (T20's figure) and wall-clock timers were off for the rest of the run, and across later deploys. Stepping the clock is no cure: MicroShift's `sysconfwatch` controller restarts MicroShift on a clock change ("Sending SIGTERM to self"). keepalived then goes to FAULT for ~10 s and the VIP moves to node 02, which in one run happened during T26c and sent both clients to node 02 for 13 s. `virsh domtime --sync` didn't help either: it syncs to the guest's emulated RTC, which was paused too.
2. **Carrier loss reconfigures the node.** A link cut (`virsh domif-setlink`) made NetworkManager deactivate the `lab-*` connection and remove its address. MicroShift saw the node's address set change ("Updating default router service status") and reprogrammed the NodePort path. OPC-UA sessions and writes on the node's *other*, uncut NICs stalled for 1–2 s, at every cut and every heal.
3. **Islands promotion stopped writes.** When keepalived promoted node 02 (3.6 s after the loss), the PLC entered CATCHING_UP (ServiceLevel 1, writes rejected) while it tried a 1 s exchange with the frozen peer. Client A had no other server: the write failed (`BadUnexpectedError`), and the client benched that server for 1 s.
4. **Runner measurement.**
   - Each phase's ±1 s padding reached into the runner's own `converge()` write pauses (~1.4 s), which then counted as a write gap.
   - Conflicts were read on node 01 only, but which node logs a concurrent write depends on which side merges the other's entries first. In that run node 02 logged them.
   - Write ids were fixed per client (A from 3,000,000, B from 4,000,000), and PLC writes are idempotent by id. On a lab that isn't torn down between runs (`lab.sh test` twice), the second run's writes repeated ids already in the journals: no new entries, so no conflicts (T26d reported 0), and "0 acked writes lost" held trivially. CI is unaffected: every run starts from a fresh install.

**Fixes:**
1. T26a no longer freezes the VM. Node loss cuts node 01's replication and island links on the host, and isolates its VRRP and VIP NIC with T20's `isolate_cmd`; the node's clock keeps running. A first version cut the VIP NIC's link instead: keepalived saw the carrier drop, went to FAULT, and its priority-0 advert reached node 02 over the management NIC (same subnet), so the VIP took over in 1.4 s like a planned stop rather than a node loss. Power loss doesn't stop a clock either: the node reboots with a correct one. The PLC's role lease now uses the monotonic clock, so a clock step can't expire it.
2. Role `lab_nets` sets `ignore-carrier=yes` for the lab interfaces (`/etc/NetworkManager/conf.d/90-lab-nets.conf`): addresses stay through a link loss, and nothing reconfigures. A production 1+1 with dedicated replication or island links needs the same setting, or a cable pull stalls clients on the node's other links.
3. In islands mode, promotion changes the role at once and runs one exchange in the background. A STANDBY already takes writes and merges every second. The startup catch-up of a restarted pod is unchanged (T22). The client retries the only remaining server every 50 ms instead of benching it for 1 s.
4. Phase windows stop at the runner's write pauses, and a phase's conflict count is the larger of the two nodes' deltas. Write ids are new on every run: a base from the clock (10 000 per second), with the writer in the fraction (A .001, B .002, VIP client .003).

**Result:** with fixes 2–4 (node loss still by `virsh suspend`), T26a's write gap was 0.30–0.34 s for island A and 0.26–0.32 s for island B over three runs, against 3.6–4.6 s RTO through the VIP for the same event; T26d's gap was 0.32–0.40 s over two runs. Three runs: unconfirmed until CI collects more.

**Guard:** T26a's node loss is link cuts plus `isolate_cmd` (`tools/run_tests.py`); the `lab_nets` NetworkManager drop-in; `test_direct_local.py` asserts that an islands promotion goes straight to ACTIVE at ServiceLevel 255 (it fails on the old code).

### 39. T27c expected a split; the shadow instance went to FAULT on both nodes (fixed)

**Symptom:** the first local run with PRP (KVM lab, 1 Jan 2027, single-writer) failed T27c: after both PRP LANs were cut for 20 s, node 02's `VI_PRP` never entered MASTER. Its states were FAULT → BACKUP on node 02 and FAULT → BACKUP → MASTER on node 01. T27a and T27b passed: 0 of 2 400 pings lost, no transition, cut proven by the port counters.

**Root cause:** `virsh domif-setlink` drops carrier on the node's own ports. With both ports down, the hsr driver takes `prp0` itself down ("Netlink reports prp0 down" in both journals), and keepalived puts an instance whose interface is down into FAULT. Node 01 also sent a priority-0 advert on the way out. No node held the shadow VIP during the cut: an outage, not a split. A MASTER/MASTER split needs carrier to stay up, such as a switch failing further away, which this cut can't produce. The test expected the wrong thing.

**Fix:** T27c is a control. It passes when `VI_PRP` changes state on both nodes and node 01 is master again after the heal. It reports the outcome (`prp_outcome`): split, or FAULT on both. Re-run of the `prp` group on the same lab: T27a–c pass.

**Guard:** `test_prp.py::test_prp_outcome` classifies the states seen in this run as "FAULT on both".

### 40. T26 unit test flaked on the GitHub-hosted runner (fixed)

**Symptom:** the lint job of the merge run for PR #3 (1 Jan 2027) failed `test_direct_local.py::test_replication_cut_only_keeps_one_writer`: 1 setpoint conflict where the test expected 0. Both clients did write only to node01 during the cut, as asserted. The same test passed locally and in the PR's own lint run.

**Root cause:** the test, not the PLC or the client. `wait_ready()` returns once both sessions are up and any write was acked. Client B's session to node02 (its own island, direct) can come up before its session to node01 (through the cross-link proxy). B then writes to node02 while A writes to node01, and those writes are concurrent. The test cut the peer link right after start-up. When a start-up write hadn't been replicated yet, the merge on heal logged it as a conflict. The test asserted an absolute count of 0, which held only while start-up happened to be fast. The slower GitHub runner widened the window. The lab's T26c wasn't affected: it gates on the change in conflicts during the phase.

**Fix:** `Islands.settled()` waits until both clients ack on node01, lets the journals converge, and records each node's conflict count. The test now asserts that the cut adds no conflict.

**Guard:** same as T26c on the lab: a phase is judged by its delta, not by state left over from start-up.

### 41. T26 never converged in single-writer mode (fixed)

**Symptom:** T26b, T26c and T26d reported "journals converged False" in both single-writer runs so far: the local KVM run of 1 Jan 2027 and CI run #45. T26d added "92.74 s after the heal". T26 is informational in single-writer mode, so neither run failed. Every earlier T26 run was in islands mode.

**Root cause:** T26's `converge()` waited for both PLCs to report equal version vectors, and required one to be present. The PLC reports `vv` only in islands mode. In single-writer mode the check could never succeed: it waited out its 90 s timeout three times per run (about 4.5 min) and reported False, whatever the journals held.

**Fix:** `plc_in_step()` compares setpoints, plus version vectors when the status has them (islands) or journal lengths when it doesn't (single-writer), the same comparison T24 uses.

**Guard:** `test_direct_local.py::test_plc_in_step_covers_both_modes`.

### 42. A truncated pull secret reached both nodes (fixed)

**Symptom:** on 1 Jan 2027, a local `lab.yml -t deploy` of the no-shell refactor reported "Install the pull secret: changed" on a node that already had it. `/etc/crio/openshift-pull-secret` was then 1 byte on both nodes, and MicroShift restarted with it. Running pods kept running (their images were cached); any new pull would have failed. It lasted about 20 minutes, on the local lab only, with CI paused.

**Root cause:** `lab.yml` read `PULL_SECRET` from the repo's `.env` with a regex that excluded quote characters, to strip the shell quoting. The value is JSON in single quotes, so the match stopped at the JSON's first double quote and kept only `{`. `site.yml` checked only that the value wasn't empty.

**Fix:** the regex takes the rest of the line and then strips one pair of matching outer quotes (the same fix for `BOOTC_USER_PASS` and the RHSM values). The parsed value's SHA-256 matched a shell-style parse of the same line, and a re-deploy restored a valid pull secret (4 registries) on both nodes.

**Guard:** `site.yml` "Check required inputs" now also requires the value to start with `{`, end with `}` and contain `"auths"`, so a truncated or mangled secret stops the deploy before it reaches a node.

### 43. `nmstatectl service` reports success when a state file fails (fixed)

**Symptom:** during the move from nmcli to nmstate, a state file with an invalid interface was written to `/etc/nmstate/` on node01 and `nmstate.service` restarted. Ansible reported the restart as OK; the interface wasn't configured.

**Root cause:** `nmstatectl service` (nmstate 2.2.64, RHEL 9.8) logs the failed file and still exits 0, so the unit ends successfully. It writes the `.applied` copy of a file only when the apply succeeds.

**Fix:** role `nmstate` (`tasks/apply.yml`) restarts the service when a state file changes or its `.applied` copy is missing or differs, then requires the `.applied` copy to exist with the state file's checksum. Otherwise it fails with a pointer to `journalctl -u nmstate`.

**Guard:** that check runs after every apply; it caught the invalid file on node01 (one deliberate test).

### 44. PRP's second port hid from the NIC lookup (fixed)

**Symptom:** the first env file written by `lab.yml -t env` had every variable of the old `lab.sh` one except `PRP_IF_A`, `PRP_IF_B` and `PRP_NET`. With it, T27 would have been skipped, and role `prp` would have removed prp0.

**Root cause:** NIC names are found by MAC. Ansible's facts report the current MAC, and an HSR/PRP device gives both ports and prp0 the first port's MAC (eth5, eth6 and prp0 all showed prpa's). prpb's own MAC wasn't visible, so the set was incomplete and the PRP lines were dropped. `lab.sh` had matched the MAC anywhere in `ip -o link`, which also shows `permaddr`.

**Fix:** the nodes' MAC-to-name map comes from `ip -j -d link` (read-only, listed as a `command` exception), keyed by `permaddr` when present, for physical NICs only (those with a `parentbus`). The regenerated env file matched the old one line for line, plus `LAB_SSH_CONFIG`.

**Guard:** `lab/kvm/tasks/env.yml` requires the VIP NIC and either all or none of the lab-network NICs; a partial set fails instead of writing an env file without it.

## Behaviour by design, reported as findings

### 19. A PLC failure on the active node isn't detected (finding)

T23 kills the PLC pod on Node 01. keepalived's check looks at MicroShift and the router, not at the application, so the VIP stays and clients wait about 10–11 s for the pod to restart on the same node. A check that also probed the application would fail over instead, at the cost of both nodes going to FAULT if the application fails on both.

### 20. Both nodes claim the VIP during a split (lab artifact)

T24 drops all traffic between the nodes; both become VRRP MASTER and both add the VIP. On the flat lab network that's an address conflict. In a plant each segment only reaches its own node. T24 reports it as information and doesn't gate on it.
