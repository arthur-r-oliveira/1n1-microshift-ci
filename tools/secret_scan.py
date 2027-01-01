#!/usr/bin/env python3
"""Fail if tracked (or given) files contain credential material.

Runs in CI (lint job) and as a git pre-commit hook (.githooks/pre-commit).
Looks for registry auth blobs (pull secrets / docker config), GitHub tokens,
private keys and JWT-like tokens. Prints file:line and the rule, never the
matched value.

    tools/secret_scan.py            # all tracked files
    tools/secret_scan.py --staged   # files staged for commit
"""
import re
import subprocess
import sys

RULES = [
    ("registry auth blob", re.compile(r'"auth"\s*:\s*"[A-Za-z0-9+/=]{20,}"')),
    ("GitHub token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")),
    ("JWT-like token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("Red Hat offline/OCM token", re.compile(r"\b(ocm_access_[0-9a-f]{16,}|uhc-pool-[0-9a-f-]{20,})")),
    ("password hash (crypt)", re.compile(r"\$(?:[156]|y|2[aby])\$[^\s$]{1,22}\$[./A-Za-z0-9]{20,}")),
]
SKIP_SUFFIXES = (".png", ".jpg", ".svg", ".ico", ".woff", ".woff2")


def files(staged):
    cmd = ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"] if staged else ["git", "ls-files"]
    return [f for f in subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.splitlines()
            if f and not f.endswith(SKIP_SUFFIXES)]


def content(path, staged):
    if staged:
        r = subprocess.run(["git", "show", f":{path}"], capture_output=True)
        return r.stdout.decode(errors="replace")
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def main():
    staged = "--staged" in sys.argv
    hits = []
    for path in files(staged):
        if path == "tools/secret_scan.py":
            continue
        for n, line in enumerate(content(path, staged).splitlines(), 1):
            for name, rx in RULES:
                if rx.search(line):
                    hits.append(f"{path}:{n}: {name}")
    if hits:
        print("Possible secrets found (values not shown):", *hits, sep="\n  ")
        print("Remove them (real values belong in the gitignored .env / GitHub secrets).")
        return 1
    print("secret scan: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
