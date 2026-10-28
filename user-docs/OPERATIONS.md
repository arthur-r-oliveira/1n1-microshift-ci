# Operations runbook

Commands assume the `gh` CLI is logged in with access to the repository. `R=arthur-r-oliveira/1n1-microshift-ci`.

## 1. Runs

| Task | Command |
|---|---|
| See recent runs | `gh run list -R $R --workflow validate.yml --limit 10` |
| Start one run now | `gh workflow run validate.yml -R $R` (add `-f teardown_before=true` if a previous run left an install behind) |
| Nightly-style run with the extras | `gh workflow run validate.yml -R $R -f run_extras=true` |
| Run with a given replication mode | `gh workflow run validate.yml -R $R -f replication_mode=islands` (or `single-writer`; default `auto` alternates by run number) |
| **Pause** continuous runs | `gh variable set CONTINUOUS_RUNS -R $R -b false` (the run in progress finishes and doesn't chain) |
| **Resume** continuous runs | `gh variable delete CONTINUOUS_RUNS -R $R`, then start one run |
| Stop right now | `gh run cancel <id> -R $R` (teardown still runs; the chain stops) |
| Commit without starting a run | put `[skip ci]` in the commit message |

Runs never overlap (concurrency group `ushift-lab`). At most one run waits in the queue.

**Local run** from a machine with SSH access to the nodes:

```bash
set -a; . ./.env; set +a              # NODE0_HOST, NODE1_HOST, VIP_ADDRESS, PULL_SECRET, NTP_SERVERS, ARGOCD_REPO_SSH_KEY_FILE …
(cd ansible && ansible-playbook site.yml)
REPLICATION_MODE=islands (cd ansible && ansible-playbook site.yml)   # optional: pick the mode (default single-writer)
REPLICATION_MODE=islands .venv/bin/python tools/run_tests.py --results-dir results   # --only static,opcua,splitbrain … ; --extras
(cd ansible && ansible-playbook teardown.yml)
```

**Pause CI before running locally**, otherwise the next CI run tears down what you deployed. `CONTINUOUS_RUNS=false` only stops the chaining; the `*/20` cron fallback can still start a run. For a long local session also run `gh workflow disable validate.yml -R $R`, and `gh workflow enable validate.yml -R $R` afterwards.

**Unit tests** (no lab needed, ~20 s): `.venv/bin/python -m pytest -q tests`. They also run in the lint job, so a broken replication rule stops the run before deploy.

Pass the same `REPLICATION_MODE` to the deploy and to `run_tests.py`: the apps read the mode from their ConfigMaps at start, and the tests read it to decide T24's pass criteria.

## 2. Dashboard

- **Lab:** `http://<bastion>:8008/`, served by httpd on the runner host from `/var/www/1n1-dashboard`. Updated by every run's publish job. The **Overview** tab covers all runs; **Run details** has the per-run deep dive (`#run=<run_id>` links to one run).
- **Artifact:** each run uploads `dashboard-<run_id>`: `gh run download <id> -R $R -n dashboard-<id> -D /tmp/dash && python3 -m http.server -d /tmp/dash`.
- **GitHub Pages:** available once the repository is public (or on a plan with private Pages). The data is kept in the `gh-pages` branch either way.
- **Offline copy** (to attach to Slack or Jira): `git fetch origin gh-pages && python3 tools/offline_dashboard.py`. It writes `dashboard-offline.html`, one file that opens from disk with no network. It has the full overview and the details of the latest 30 runs (about 1.2 MB). `--runs 0` includes the details of every run (about 9 MB for 265 runs); `--run <id>` adds one run. Time ranges count from the build time shown in the header.

## 3. Secrets and credentials

| Secret | Rotate by |
|---|---|
| `PULL_SECRET` | Request a rotation in OCM (`ocm post /api/accounts_mgmt/v1/accounts/<id>/pull_secret_rotation`, see the "How to request pull-secret rotation" KCS), download the new secret **into `.env` only**, then `set -a; . ./.env; set +a; printf '%s' "$PULL_SECRET" \| gh secret set PULL_SECRET -R $R` |
| `ARGOCD_REPO_SSH_KEY` | `ssh-keygen -t ed25519 -N "" -f ~/.ssh/1n1-microshift-ci-argocd`, add the `.pub` as a **read-only** deploy key (Settings → Deploy keys), `gh secret set ARGOCD_REPO_SSH_KEY -R $R < ~/.ssh/1n1-microshift-ci-argocd`, delete the old deploy key |
| `NODE0_HOST`, `NODE1_HOST`, `VIP_ADDRESS`, `VIP2_ADDRESS`, `NTP_SERVERS` | `gh secret set <NAME> -R $R` (values from `.env`) |

Never paste secrets into `.env.example`, chat tools or tickets. The pre-commit hook (`git config core.hooksPath .githooks`) and the CI secret scan block registry auth blobs, tokens and keys.

## 4. Runner (bastion)

- **Service:** `systemctl status actions.runner.arthur-r-oliveira-1n1-microshift-ci.bastion-ushift-lab`. Runs as the user `gha-runner`, whose SSH key is authorized for root on both nodes.
- **Re-register** (e.g. after the repository was recreated):
  ```bash
  TOKEN=$(gh api -X POST repos/$R/actions/runners/registration-token --jq .token)
  # on the bastion, as root:
  cd /home/gha-runner/actions-runner && ./svc.sh stop; rm -f .runner .credentials .credentials_rsaparams
  sudo -u gha-runner ./config.sh --unattended --url https://github.com/$R --token "$TOKEN" \
       --name bastion-ushift-lab --labels ushift-lab --work _work --replace
  ./svc.sh start
  ```
- **SELinux:** if the service fails with `203/EXEC`, label the start script:
  `semanage fcontext -a -t bin_t '/home/gha-runner/actions-runner/runsvc\.sh'; restorecon -v /home/gha-runner/actions-runner/runsvc.sh`.
- **Toolchain:** the workflow builds it under `~gha-runner/.cache/1n1-ci` (`tools/ci-setup.sh`). Delete that directory to force a rebuild.

## 5. Host preparation (once per node)

1. Register RHEL to the CDN.
2. Run `ansible-playbook storage.yml` if VG `rhel` has no free space (drops the `/home` LV; homes move to `/var/home`).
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
