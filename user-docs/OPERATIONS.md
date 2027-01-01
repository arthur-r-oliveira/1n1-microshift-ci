# Operations runbook

Commands assume the `gh` CLI is logged in with access to the repository. `R=arthur-r-oliveira/1n1-microshift-ci`.

## 1. Runs

| Task | Command |
|---|---|
| See recent runs | `gh run list -R $R --workflow validate.yml --limit 10` |
| Start one run now | `gh workflow run validate.yml -R $R` (add `-f teardown_before=true` if a previous run left an install behind) |
| Run with the extras (as the weekly run does) | `gh workflow run validate.yml -R $R -f run_extras=true` |
| Run with a given replication mode | `gh workflow run validate.yml -R $R -f replication_mode=islands` (or `single-writer`; default `auto` alternates by run number) |
| **Start** continuous runs (back to back, ~3/hour) | `gh variable set CONTINUOUS_RUNS -R $R -b true`, then start one run |
| **Stop** continuous runs (back to the weekly schedule) | `gh variable delete CONTINUOUS_RUNS -R $R`. The run in progress still chains one more: GitHub fixes `vars` when a run starts (FAILURES.md #37). To free the lab now, also cancel it: `gh run cancel <id> -R $R` |
| Pause the weekly schedule | `gh workflow disable validate.yml -R $R`; resume with `gh workflow enable validate.yml -R $R` |
| Stop right now | `gh run cancel <id> -R $R` (teardown still runs; the chain stops) |
| Commit without starting a run | put `[skip ci]` in the commit message |

Scheduled runs: **Mondays 16:30 Europe/Lisbon**, with the extras (README "Schedule"). Runs never overlap (concurrency group `ushift-lab`). At most one run waits in the queue.

**Local run** from a machine with SSH access to the nodes:

```bash
set -a; . ./.env; set +a              # NODE0_HOST, NODE1_HOST, VIP_ADDRESS, PULL_SECRET, NTP_SERVERS, ARGOCD_REPO_SSH_KEY_FILE …
(cd ansible && ansible-playbook site.yml)
REPLICATION_MODE=islands (cd ansible && ansible-playbook site.yml)   # optional: pick the mode (default single-writer)
REPLICATION_MODE=islands .venv/bin/python tools/run_tests.py --results-dir results   # --only static,opcua,splitbrain … ; --extras
(cd ansible && ansible-playbook teardown.yml)
```

**Pause CI before running locally**, otherwise the next CI run tears down what you deployed. Avoid Monday 16:30 Lisbon or disable the workflow (`gh workflow disable validate.yml -R $R`, then `gh workflow enable validate.yml -R $R` afterwards); a push to `main` also starts a run.

**Unit tests** (no lab needed, ~20 s): `.venv/bin/python -m pytest -q tests`. They also run in the lint job, so a broken replication rule stops the run before deploy.

Pass the same `REPLICATION_MODE` to the deploy and to `run_tests.py`: the apps read the mode from their ConfigMaps at start, and the tests read it to decide T24's pass criteria.

## 2. Dashboard

- **Lab:** KVM lab: `python3 -m http.server --bind 127.0.0.1 --directory site-kvm 8088` on the workstation (local runs; CI runs land in `gh-pages`). Earlier: `http://<bastion>:8008/`, served by httpd on the runner host from `/var/www/1n1-dashboard`. Updated by every run's publish job. The **Overview** tab covers all runs; **Run details** has the per-run deep dive (`#run=<run_id>` links to one run).
- **Artifact:** none since 20 Nov 2026 (FAILURES.md #35): the site is the `gh-pages` branch, or the offline copy below.
- **GitHub Pages:** https://arthur-r-oliveira.github.io/1n1-microshift-ci/, built from the `gh-pages` branch after each publish (a few minutes). Check with `gh api repos/$R/pages --jq .status`. Runs before 4 Dec 2026 show no "logs" link: their Actions history was deleted.
- **Offline copy** (to attach to Slack or Jira): `git fetch origin gh-pages && python3 tools/offline_dashboard.py`. It writes `dashboard-offline.html`, one file that opens from disk with no network. It has the full overview and the details of the latest 30 runs (about 1.2 MB). `--runs 0` includes the details of every run (about 9 MB for 265 runs); `--run <id>` adds one run. Time ranges count from the build time shown in the header.

## 3. Secrets and credentials

| Secret | Rotate by |
|---|---|
| `PULL_SECRET` | Request a rotation in OCM (`ocm post /api/accounts_mgmt/v1/accounts/<id>/pull_secret_rotation`, see the "How to request pull-secret rotation" KCS), download the new secret **into `.env` only**, then `set -a; . ./.env; set +a; printf '%s' "$PULL_SECRET" \| gh secret set PULL_SECRET -R $R` |
| `ARGOCD_REPO_SSH_KEY` | `ssh-keygen -t ed25519 -N "" -f ~/.ssh/1n1-microshift-ci-argocd`, add the `.pub` as a **read-only** deploy key (Settings → Deploy keys), `gh secret set ARGOCD_REPO_SSH_KEY -R $R < ~/.ssh/1n1-microshift-ci-argocd`, delete the old deploy key |
| `NODE0_HOST`, `NODE1_HOST`, `VIP_ADDRESS`, `VIP2_ADDRESS`, `NTP_SERVERS` | `gh secret set <NAME> -R $R` (values from `.env`) |

Never paste secrets into `.env.example`, chat tools or tickets. The pre-commit hook (`git config core.hooksPath .githooks`) and the CI secret scan block registry auth blobs, tokens and keys.

## 4. Runner

**Since 19 Nov 2026: the KVM workstation.** `ansible-playbook -i lab/kvm/inventory.yml lab/kvm/lab.yml -t runner` sets it up. It is idempotent, so re-run it after a reinstall. The first registration needs a token with admin rights on the repo: `GITHUB_TOKEN=$(gh auth token)` in front of the command.
- Downloads the GitHub Actions runner to `~/.local/share/ushift-lab-runner` and registers it as `kvm-ushift-lab` with label `ushift-lab`.
- Runs it as the **user** service `ushift-lab-runner.service` with linger, so it starts at boot without sudo. `systemctl --user status ushift-lab-runner`; logs with `journalctl --user -u ushift-lab-runner`.
- Sets `LAB_SSH_CONFIG=~/.config/ushift-lab/ssh_config` in the unit. Ansible (`ansible/inventory/hosts.yml`), `run_tests.py`, `resources.py` and `tools/ci.py` pass it to `ssh -F`, so they reach `ushift-node01`/`ushift-node02`. The unit also sets `Environment=PATH=`: `run.sh` ignores the runner's `.path` (FAILURES.md #34).
- Sets both VMs to autostart with the host.

Repo settings for this lab:

| Kind | Name | Value |
|---|---|---|
| Secret | `NODE0_HOST`, `NODE1_HOST` | `ushift-node01`, `ushift-node02` (SSH aliases) |
| Secret | `VIP_ADDRESS` | the lab VIP (see `~/.config/ushift-lab/env`) |
| Variable | `VIP_INTERFACE` | `eth1` |
| Variable | `BUGGY_APP_ENABLED` | `true` |
| Secret | `CLIENT_A_HOST`, `CLIENT_B_HOST` | `ushift-client-a`, `ushift-client-b` (SSH aliases; T26) |
| Secret | `REPL_NET`, `ISLAND_A_NET`, `ISLAND_B_NET` | the three /24 prefixes from `~/.config/ushift-lab/env` |
| Variable | `REPL_IF`, `ISLAND_A_IF`, `ISLAND_B_IF` | the NIC names from `~/.config/ushift-lab/env` (`eth2`–`eth4`) |
| Secret | `PRP_NET` | the `prp0` /24 prefix from `~/.config/ushift-lab/env` (T27) |
| Variable | `PRP_IF_A`, `PRP_IF_B` | the PRP NIC names from `~/.config/ushift-lab/env` (`eth5`, `eth6`) |
| Variable | `PRP_ENABLED` | unset (on). `false` skips `prp0`, and T27 then reports skip |
| Variable | `SKIP_TEST_GROUPS` | unset. Comma-separated test groups to leave out, e.g. `prp` to skip T27 but keep `prp0` |

`NTP_SERVERS` is unset, so chrony uses its default pool.

CI runs only while the workstation is on: keep it on (not suspended) on Mondays at 16:30 Lisbon time, or that week's run is missed. A run interrupted by suspend fails or hangs. The next run's deploy and teardown recover the lab; cancel a hung run with `gh run cancel <id> -R $R`.

**Before: the bastion VM.** The runner `bastion-ushift-lab` ran as `gha-runner` on a RHEL bastion. It went offline in Nov 2026, and its registration was removed when the KVM lab took over. To bring a bastion back, register it with the same label and set the secrets back to that lab's hosts (values in `.env`).

## 5. Host preparation (once per node)

1. Register RHEL to the CDN.
2. Run `ansible-playbook storage.yml` to give app PVCs their own thin pool. With a blank second disk, set `STORAGE_APPS_DISK=/dev/<disk>`: it becomes VG `apps`. Without one, the playbook drops the `/home` LV (homes move to `/var/home`) and carves the pool from VG `rhel`. Run the next deploy with `teardown_before`.
3. Make sure an NTP server reachable from the nodes is in `NTP_SERVERS`.
4. Provide the second NIC for the VIPs. It may come with a DHCP profile; `vip_nic` removes it. The VIP addresses must be reserved.

## 6. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `ovnkube-master` CrashLoopBackOff, `sysctl net.ipv6.conf.all.forwarding: No such file` | Kernel argument `ipv6.disable=1` | The `microshift` role removes it and reboots; keep IPv6 disabled via sysctl |
| `vg-manager` restarts during deploy (`connection refused` to 10.43.0.1) | MicroShift restarts while config is applied | Harmless; it settles once the API is stable |
| keepalived restart fails with `D-Bus connection terminated` | keepalived 2.2.8 once sent SIGTERM to PID 1 on restart with scripts in flight | The handler reloads instead of restarting; scripts stay far inside their timeouts |
| Cross-node timings look off by seconds | Node clocks not synchronized (lab blocks the public pool) | Set `NTP_SERVERS`; the `timesync` role fails the deploy if unsynchronized |
| Teardown: `Failed to remove logical volume` | kubelet volume mounts left after `microshift-cleanup-data` | Teardown unmounts `/var/lib/kubelet/*` first; run it again |
| Argo CD apps `Unknown` / "Failed to load target state" | Repository is private and Argo CD has no credentials | Check `ARGOCD_REPO_SSH_KEY` and the deploy key; `oc -n openshift-gitops get secret repo-1n1-microshift-ci` |
| Deploy fails pulling images after a while | Pull secret revoked or rotated | Update `PULL_SECRET` (section 3); pause runs until then |
| Both store/PLC instances report ACTIVE | Role signal not from keepalived | Roles must come only from keepalived; check `/run/keepalived-app-role` and the hooks on both nodes |
| A run fails at lint and nothing chains | Intentional (no failure loops) | Fix the commit; start one run to resume |
| T24 fails in single-writer mode with "every loss reported: False" | A write was lost without being listed as discarded | A replication bug: check `discarded` in the store `/stats` and PLC `/status` on both nodes |
| T24 in islands: "both islands served: False" | Node 02 didn't promote during the split (VRRP adverts still arrived) | Check that the split rules were applied on both nodes (`journalctl -u ci-split-*`); a third path between the nodes bypasses them |
| No resource data for a run | The sampler unit didn't start (no `python3` on the node, or `/run` not writable) | `systemctl status 'ci-sampler-*'` on the node; it falls back to `/usr/libexec/platform-python` |
| A `ci-sampler-*` unit or split rules left behind after a cancelled run | The runner was stopped mid-test | `systemctl stop 'ci-sampler-*'`. Let `ci-split-*` units finish: they remove their iptables rules after 30 s. If one was stopped early, remove the rules by hand: `iptables -S \| grep <peer-ip>` and `iptables -t raw -S \| grep <peer-ip>`, then `-D` each |

**Where to look:**
- the GitHub run page: job summary, collapsible keepalived and client log groups;
- the `results-<run_id>` and `junit-<run_id>` artifacts;
- unredacted evidence on the runner in `~gha-runner/1n1-ci-evidence/<run_id>/`.

## 7. Local KVM lab (`lab/kvm/lab.yml`)

The same 1+1 lab on a Fedora KVM workstation. It is for trying changes (e.g. T25) without the CI lab. Two RHEL 9.8 VMs (4 vCPU, 16 GiB, 120 GiB root, a blank 40 GiB second disk) sit on a private NAT network. Each has a management NIC and a VIP NIC on the same subnet, as in the CI lab. Nothing is published to gh-pages.

Everything is one playbook, run as you (libvirt group, no sudo); tags pick the step. Sizes and addresses are in `lab/kvm/vars.yml`; override any of them with `-e`, e.g. `-e lab_vcpus=8`. Commands below run from the repository root, with:

```bash
L="ansible-playbook -i lab/kvm/inventory.yml lab/kvm/lab.yml"
```

**Shared with CI:** when this host also runs the self-hosted runner, CI and `lab.yml` drive the same VMs. Tags `deploy`, `test` and `down` refuse to start while a CI job runs (`-e lab_force=true` overrides). Nothing stops CI from starting during a local run, so pause it first: stop continuous runs and cancel the run in flight (§1, FAILURES.md #37).

**Once:**
1. `sudo systemctl enable --now virtqemud.socket virtnetworkd.socket virtstoraged.socket virtnodedevd.socket`, then `sudo usermod -aG libvirt $USER`, then log in again.
2. Workstation packages: `sudo dnf install python3-libvirt python3-lxml python3-pycdlib python3-psutil`, then `ansible-galaxy collection install -r ansible/requirements.yml`. The playbook runs its local modules with `/usr/bin/python3`, because the libvirt bindings aren't on PyPI for every Python. `virt-install` and `xorriso` are no longer needed.
3. For the deploy, the Python that runs Ansible needs the `kubernetes` client (`requirements-ci.txt`), and `kubectl` or `kustomize` must be on PATH: the `kubernetes.core` tasks run on this host.
4. Download the RHEL 9.8 KVM guest image (qcow2) from the Customer Portal to `~/Downloads/rhel-9.8-x86_64-kvm.qcow2`, or pass `-e rhel_image=<path>`.
5. Create an activation key (console.redhat.com → Inventory → Activation Keys). Write `RHSM_ORG=...` and `RHSM_ACTIVATION_KEY=...` to `~/.config/ushift-lab/rhsm.env`, mode 0600.
6. `PULL_SECRET` and the optional `BOOTC_USER_PASS` come from the environment or the repo's `.env`. Only those lines of `.env` are read.

**Run:**

| Step | Command | Notes |
|---|---|---|
| VMs and networks | `$L -t up` | The NAT network, five isolated networks (replication, island A, island B, PRP LAN A, PRP LAN B), the storage pool, and both node VMs. Every NIC is defined when the VM is created, in this order: management, VIP, `repl`, `isla`, `islb`, `prpa`, `prpb`. cloud-init registers the VMs. `~/.config/ushift-lab` holds a lab-only SSH key, the lab's `ssh_config` and the env file (NIC names and prefixes). A VM that already exists is left as it is |
| Image-mode nodes | `$L -t up -e node_image=/path/disk.qcow2` | Nodes from a bootc qcow2, not registered ([IMAGE-MODE.md](IMAGE-MODE.md)) |
| Env file only | `$L -t env` | Rewrites `~/.config/ushift-lab/env` from the running nodes. `-e lab_prp_enabled=false` writes `PRP_ENABLED=false`, so no `prp0` |
| Island clients for T26 | `$L -t clients` | Two RHEL 9.8 VMs (1 vCPU, 1.5 GiB, registered with the same activation key): a management NIC plus a static address on their island network (nmstate state file `20-island`), and `asyncua` in a venv at `/opt/opcua-client` |
| Build host for bootc | `$L -t bastion` | RHEL 9.8 VM (4 vCPU, 8 GiB) with podman, git and ansible-core ([IMAGE-MODE.md](IMAGE-MODE.md)) |
| Deploy | `$L -t deploy` | `storage.yml` (second disk → VG `apps`) and `site.yml` from this checkout, as a child `ansible-playbook` with the env file loaded: `APP_DEPLOY_METHOD=direct`, `BUGGY_APP_ENABLED=true`. Role `lab_nets` sets the addresses on the isolated networks, role `prp` builds `prp0`. The nodes pull DotNetBuggyApp from quay.io by digest. Log: `~/.config/ushift-lab/deploy.log` |
| Test | `$L -t test` (default `--extras`). Other arguments: `$L -t test -e '{"lab_test_args": ["--only", "edge"]}'` | Results in `results/kvm/`, raw evidence in `~/.config/ushift-lab/raw`, output in `~/.config/ushift-lab/test.log`, site in `site-kvm/`. A run from a tree with local changes gets `+dirty` in its ref. T27 alone: `["--only", "prp"]`; without it: `["--skip", "prp"]` |
| Dashboard | `python3 -m http.server --bind 127.0.0.1 --directory site-kvm 8088` | `http://127.0.0.1:8088/`, localhost only |
| Share | `python3 tools/offline_dashboard.py --site site-kvm -o dashboard-offline-kvm.html` | One file for Slack or Jira |
| Ring dump | `(set -a; . ~/.config/ushift-lab/env; set +a; cd ansible && ansible-playbook rings.yml)` (`-e rings=1,3` for some rings) | Each ring's live config on both nodes, as raw CLI output. Read-only |
| Live view | `set -a; . ~/.config/ushift-lab/env; set +a; python3 tools/edgewatch.py` | One screen: per-core CPU (platform vs app cores), memory, MicroShift+etcd memory, per-pod CPU/memory/last end, API latency, VIP, PLC roles. Keys `m` `c` `d` trigger the runaway app on Node 01, `r` restarts it, `q` quits |
| Cockpit + PCP | `$L -t cockpit` | `https://<node>:9090`, user `demo`, password in `~/.config/ushift-lab/cockpit.pass`. Local lab only: not in `site.yml`, so CI runs don't carry its overhead. PSI is off on RHEL 9 unless the kernel argument `psi=1` is set |
| CI runner | `$L -t runner` | See §4 |
| Remove | `$L -t down` (the node and client VMs with their disks; `-e down_all=true` also the bastion and the networks) | Also removes the env file and `known_hosts`. The base images stay in the pool |

**Your own shell:** the `ushift-*` aliases exist only in the lab's SSH config: `ssh -F ~/.config/ushift-lab/ssh_config ushift-node01` (root, lab key). The tools find it through `LAB_SSH_CONFIG`, which the env file sets, so load the env file first (`set -a; . ~/.config/ushift-lab/env; set +a`). Every lab VM also has a user `redhat` (group `wheel`, sudo without a password, the lab key). With `BOOTC_USER_PASS` set, cloud-init gives it that password as a SHA-512 hash, for `virsh console`; password SSH stays off (`ssh_pwauth: false`).

**Known behaviour on the first deploy (19 Nov 2026, one lab):**

| Symptom | Cause | What to do |
|---|---|---|
| Deploy waits at "Wait for Argo CD", pods in `ImagePullBackOff` | First pull of `argocd-rhel9` took 119 s from registry.redhat.io; the kubelet backs off between tries | Wait until the pods run (`oc -n openshift-gitops get pods`), then `$L -t deploy` again |
| Deploy stops with "unreachable" after the laptop slept | Suspend pauses the VMs and drops Ansible's SSH sessions | `$L -t deploy` again; every step is idempotent |
| `Could not resolve hostname ushift-node01` | `ssh` or a tool run without the lab's SSH config | `ssh -F ~/.config/ushift-lab/ssh_config`, or load the env file (it sets `LAB_SSH_CONFIG`) |

The VIP NIC is `eth1` on the RHEL KVM guest image (classic interface names). Tags `up`, `env` and `clients` find each NIC by MAC and write the names to `~/.config/ushift-lab/env`. They read `ip -j -d link`, which also reports the permanent MAC: PRP gives its second port the first port's MAC. The roles take one NIC name per network, so writing the env file stops if a NIC has different names on the two nodes.

The nodes are reached as `ushift-node01` and `ushift-node02`, not by IP. `run_tests.py` redacts each host name and its first label, so an IP as `NODE0_HOST` would redact its first octet everywhere.

