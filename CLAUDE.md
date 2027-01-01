# CLAUDE.md

CI that deploys the 1+1 MicroShift + keepalived pattern of [KCS 7127121](https://access.redhat.com/solutions/7127121) on two lab nodes, checks each claim in the article, and publishes the results. Start with the [README](README.md); design in [user-docs/HLD.md](user-docs/HLD.md), details in [user-docs/LLD.md](user-docs/LLD.md).

## Commands

```bash
python -m pytest -q tests          # unit tests, no lab; test_split_local.py starts real store/PLC processes (~20 s)
python tools/secret_scan.py        # also the pre-commit hook: git config core.hooksPath .githooks
yamllint -s ansible apps .github lab bootc
(cd ansible && ansible-lint site.yml teardown.yml storage.yml rings.yml)
ansible-lint lab/kvm/lab.yml bootc/bootc.yml
```

The lab itself only runs from GitHub Actions on `main` (self-hosted runner `ushift-lab`). Locally there is no lab and no `.env`.

## Where results live

- Every run publishes a redacted JSON to the `gh-pages` branch: `data/index.json` (one summary per run) and `data/runs/<run_id>.json` (tests, timelines, keepalived journals per event). Read them with `git fetch origin gh-pages && git show origin/gh-pages:data/runs/<id>.json`. This is the evidence base for any claim; the `gh` CLI isn't installed on the maintainer's Windows machine.
- Filter runs by `sha` to look only at a given code version. Replication mode follows run-number parity (odd single-writer, even islands), so runs missing from the index skew the mix.

## Rules that matter here

- **Claims need evidence.** A finding in `tools/findings.json` cites the runs it rests on (count, date, commit) and the article sentence it addresses. Never generalize from a handful of runs: a review on 25 Oct 2026 withdrew a timing finding built on five hand-picked runs. Single observations are "unconfirmed".
- **Gate near the claim and on the right metric.** T05/T06 gate on time to Node 02's first answer, not client downtime: `systemctl stop microshift` leaves Node 01's pods serving, so downtime hides the failover. A planned stop (priority-0 advert, ~0.6 s takeover) is not a node loss (3.61 s VRRP master-down interval); say which one a number describes.
- **Check which side lost, not only how many.** Equal write counts on both sides hid a real data-loss race (FAILURES.md #25). Split-brain tests verify per writer.
- **No fixed sleeps in tests.** Wait on the real condition with a timeout (`wait_for` in `tests/test_split_local.py`); lint runs on slower GitHub-hosted runners.
- **Every diagnosed failure gets a FAILURES.md entry** (symptom, root cause, fix, guard), and its summary row.
- **No shell scripts.** Automation is Ansible with native modules; networking is nmstate state files (role `nmstate`), never nmcli; helpers are Python. A `command` task only where no module fits (no shell syntax), with `# noqa: command-instead-of-module -- <reason>`; LLD lists the exceptions. `tests/test_policy.py` enforces it.
- **No lab identifiers anywhere public**: hostnames, IPs, MACs and the domain stay in `.env`/secrets. `run_tests.py` redacts; `publish.py` refuses leaks. Don't echo identifiers in logs or errors.
- **Pull requests never reach the lab runner.** Only `lint` runs for PRs (GitHub-hosted). Keep it that way when editing `.github/workflows/validate.yml`.
- **Red Hat content**: workloads use Red Hat Hardened Images (`registry.access.redhat.com/hi/`) and keepalived from RHEL AppStream; prefer Red Hat images when adding anything.

## Conventions

- Docs are plain and specific: numbers with units and run counts, short sentences, tables for comparisons. Match the existing style in `user-docs/`.
- Docs-only commits end their subject with `[skip ci]`; the workflow's path filter also skips them.
- Files are stored LF (`.gitattributes`). The Windows checkout shows CRLF warnings on commit; they're harmless. Scripted edits should preserve the file's existing line endings.
- Branch for changes; the maintainer pushes and merges PRs. Don't commit or push unless asked.
