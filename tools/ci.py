#!/usr/bin/env python3
"""The workflow's step logic (.github/workflows/validate.yml), one subcommand
per step, so the workflow's run: lines are single commands.

    python3 tools/ci.py gate             # scheduled runs: only the cron entry that is 16:30 in Lisbon
    python3 tools/ci.py mask             # ::add-mask:: every lab host name, domain and address
    python3 tools/ci.py mode             # REPLICATION_MODE by run-number parity (odd single-writer)
    python3 tools/ci.py keep-results     # copy results.json to ~/1n1-ci-results/<run id>
    python3 tools/ci.py restore-results  # use that copy when the artifact is missing
    python3 tools/ci.py stub             # results of a run that stopped before the tests
    python3 tools/ci.py pages-checkout   # gh-pages in a worktree at site/
    python3 tools/ci.py lab-dashboard    # copy site/ to LAB_DASHBOARD_DIR when writable
    python3 tools/ci.py pages-push       # gh-pages as a single commit
    python3 tools/ci.py pages-cleanup    # remove the site/ worktree
    python3 tools/ci.py queue-next       # dispatch the next run (CONTINUOUS_RUNS)

Inputs come from the environment the workflow sets. No lab identifier is
printed except inside ::add-mask:: commands.
"""
import datetime
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parent.parent
MASK_HOSTS = ("NODE0_HOST", "NODE1_HOST", "CLIENT_A_HOST", "CLIENT_B_HOST")
KEEP_DAYS = 7
# Lisbon is UTC+1 in summer, UTC+0 in winter: one cron entry per offset.
CRON_BY_OFFSET = {datetime.timedelta(hours=1): "30 15 * * 1", datetime.timedelta(0): "30 16 * * 1"}


def env(name, default=""):
    return os.environ.get(name) or default


def write_kv(var, key, value):
    """Append key=value to the file GitHub names in $var (GITHUB_OUTPUT, GITHUB_ENV)."""
    path = os.environ.get(var)
    if path:
        with open(path, "a") as f:
            f.write(f"{key}={value}\n")


# ---------------------------------------------------------------- gate

def gate_decision(event, schedule, now=None):
    if event != "schedule":
        return True
    now = now or datetime.datetime.now(ZoneInfo("Europe/Lisbon"))
    return schedule == CRON_BY_OFFSET.get(now.utcoffset())


def cmd_gate():
    event, schedule = env("EVENT"), env("SCHEDULE")
    run = "true" if gate_decision(event, schedule) else "false"
    write_kv("GITHUB_OUTPUT", "run", run)
    print(f"event={event} schedule='{schedule}' run={run}")


# ---------------------------------------------------------------- mask

def host_parts(host):
    """The short name and the domain, as the shell version masked them (${h%%.*}, ${h#*.})."""
    return {host.split(".", 1)[0], host.split(".", 1)[-1]}


def resolve(host):
    """IPv4 addresses from DNS and, for SSH-config aliases (the KVM lab), from ssh -G."""
    ips = set()
    try:
        ips |= {ai[4][0] for ai in socket.getaddrinfo(host, None, socket.AF_INET)}
    except OSError:
        pass
    ssh = ["ssh"] + (["-F", os.environ["LAB_SSH_CONFIG"]] if os.environ.get("LAB_SSH_CONFIG") else [])
    try:
        out = subprocess.run(ssh + ["-G", host], capture_output=True, text=True, timeout=10).stdout
        ips |= {line.split()[1] for line in out.splitlines() if line.startswith("hostname ") and len(line.split()) > 1}
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ips


def mask_values(hosts, resolver=resolve):
    values = set()
    for h in hosts:
        if h:
            values |= host_parts(h) | resolver(h)
    return sorted(v for v in values if v)


def cmd_mask():
    for v in mask_values([env(k) for k in MASK_HOSTS]):
        print(f"::add-mask::{v}")


# ---------------------------------------------------------------- replication mode

def replication_mode(mode_input, run_number):
    if mode_input and mode_input != "auto":
        return mode_input
    return "single-writer" if int(run_number) % 2 == 1 else "islands"


def cmd_mode():
    mode = replication_mode(env("MODE_INPUT", "auto"), env("GITHUB_RUN_NUMBER", "0"))
    write_kv("GITHUB_ENV", "REPLICATION_MODE", mode)
    print(f"replication mode: {mode}")


# ---------------------------------------------------------------- results kept on the runner

def results_home():
    return Path.home() / "1n1-ci-results"


def keep_results(results, home, run_id, now=None):
    if results.is_file():
        d = home / run_id
        d.mkdir(parents=True, exist_ok=True)
        shutil.copy2(results, d / "results.json")
    cutoff = (now or time.time()) - KEEP_DAYS * 86400
    for d in home.iterdir() if home.is_dir() else []:
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)


def restore_results(results, home, run_id):
    kept = home / run_id / "results.json"
    if not results.is_file() and kept.is_file():
        results.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(kept, results)
        return True
    return False


def cmd_keep_results():
    keep_results(Path("results/results.json"), results_home(), env("GITHUB_RUN_ID", "local"))


def cmd_restore_results():
    if restore_results(Path("results/results.json"), results_home(), env("GITHUB_RUN_ID", "local")):
        print("using the runner's copy of the results")


# ---------------------------------------------------------------- stub results

def stopped_stage(lint, deploy):
    if lint != "success":
        return "lint"
    if deploy != "success":
        return "deploy"
    return "test"


def cmd_stub():
    results = Path("results/results.json")
    if results.is_file():
        return
    stage = stopped_stage(env("LINT"), env("DEPLOY"))
    mode = replication_mode(env("MODE_INPUT", "auto"), env("GITHUB_RUN_NUMBER", "0"))
    subprocess.run([sys.executable, str(REPO / "tools/publish.py"), "--stub", stage, str(results)],
                   check=True, env={**os.environ, "REPLICATION_MODE": mode})


# ---------------------------------------------------------------- gh-pages

def git(*args, cwd=None, check=True, quiet=False):
    return subprocess.run(["git", *args], cwd=cwd, check=check,
                          stdout=subprocess.DEVNULL if quiet else None)


def cmd_pages_checkout():
    if git("ls-remote", "--exit-code", "--heads", "origin", "gh-pages", check=False, quiet=True).returncode == 0:
        git("fetch", "-q", "origin", "gh-pages")
        git("worktree", "add", "site", "origin/gh-pages")
        git("-C", "site", "checkout", "-q", "-B", "gh-pages")
    else:
        git("worktree", "add", "--detach", "site")
        git("-C", "site", "checkout", "-q", "--orphan", "gh-pages")
        git("-C", "site", "rm", "-rqf", ".")


def copy_site(site, dest):
    if not (dest.is_dir() and os.access(dest, os.W_OK)):
        return False
    shutil.copytree(site, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))
    return True


def cmd_lab_dashboard():
    dest = Path(env("LAB_DASHBOARD_DIR", "/var/www/1n1-dashboard"))
    if copy_site(Path("site"), dest):
        print("lab dashboard updated")
    else:
        print(f"no writable {dest} on this runner, skipping")


def cmd_pages_push():
    # The run history lives in data/ files, so the branch is kept as a single
    # commit instead of growing by one commit per run.
    site = "site"
    git("config", "user.name", "github-actions[bot]", cwd=site)
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com", cwd=site)
    git("checkout", "-q", "--orphan", "gh-pages-next", cwd=site)
    git("add", "-A", cwd=site)
    git("commit", "-qm", f"Dashboard after run {env('GITHUB_RUN_NUMBER')} ({env('GITHUB_SHA')})", cwd=site)
    git("push", "-qf", "origin", "HEAD:gh-pages", cwd=site)


def cmd_pages_cleanup():
    git("worktree", "remove", "--force", "site", check=False)


# ---------------------------------------------------------------- continuous runs

def cmd_queue_next():
    url = f"{env('GITHUB_API_URL', 'https://api.github.com')}/repos/{env('GITHUB_REPOSITORY')}/actions/workflows/validate.yml/dispatches"
    req = urllib.request.Request(url, method="POST", data=json.dumps({"ref": "main"}).encode(), headers={
        "Authorization": f"Bearer {env('GH_TOKEN')}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30):
        pass
    print("next run queued")


COMMANDS = {name[4:].replace("_", "-"): fn for name, fn in globals().items() if name.startswith("cmd_")}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in COMMANDS:
        sys.exit(f"usage: ci.py {{{','.join(COMMANDS)}}}")
    COMMANDS[argv[0]]()


if __name__ == "__main__":
    main()
