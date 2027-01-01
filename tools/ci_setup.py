#!/usr/bin/env python3
"""Prepare the CI toolchain on a runner: a Python >= 3.12 venv with pinned
ansible-core/ansible-lint/yamllint (requirements-ci.txt) plus the pinned
collections (ansible/requirements.yml), cached under ~/.cache/1n1-ci keyed by
those two files. In GitHub Actions the venv and collections are exported to
later steps of the job. A bootstrap outside Ansible: it installs Ansible.

    python3 tools/ci_setup.py
"""
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PYTHONS = ("python3.14", "python3.13", "python3.12")
REQUIRED_COLLECTIONS = ("community/general", "ansible/posix", "kubernetes/core")


def cache_key(repo=REPO):
    """Same bytes as the shell version hashed (cat of both files): existing caches stay valid."""
    data = (repo / "requirements-ci.txt").read_bytes() + (repo / "ansible/requirements.yml").read_bytes()
    return hashlib.sha256(data).hexdigest()[:12]


def find_python():
    for name in PYTHONS:
        if shutil.which(name):
            return name
    sys.exit("Python >= 3.12 is required (dnf install python3.12)")


def run(argv, **kw):
    subprocess.run(argv, check=True, **kw)


def main():
    py = find_python()
    key = cache_key()
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "1n1-ci"
    venv = base / f"venv-{py}-{key}"
    coll = base / f"collections-{key}"

    if not os.access(venv / "bin/ansible-playbook", os.X_OK):
        run([py, "-m", "venv", str(venv)])
        run([str(venv / "bin/pip"), "install", "-q", "--upgrade", "pip"])
        run([str(venv / "bin/pip"), "install", "-q", "-r", str(REPO / "requirements-ci.txt")])
    if not all((coll / "ansible_collections" / c).is_dir() for c in REQUIRED_COLLECTIONS):
        # Restrict the lookup to coll, or galaxy skips collections found elsewhere.
        run([str(venv / "bin/ansible-galaxy"), "collection", "install", "-r", str(REPO / "ansible/requirements.yml"),
             "-p", str(coll)], env={**os.environ, "ANSIBLE_COLLECTIONS_PATH": str(coll)})

    if os.environ.get("GITHUB_PATH"):
        with open(os.environ["GITHUB_PATH"], "a") as f:
            f.write(f"{venv / 'bin'}\n")
        with open(os.environ["GITHUB_ENV"], "a") as f:
            f.write(f"ANSIBLE_COLLECTIONS_PATH={coll}\n")
    version = subprocess.run([str(venv / "bin/python"), "--version"], capture_output=True, text=True).stdout.strip()
    ansible = subprocess.run([str(venv / "bin/ansible"), "--version"], capture_output=True, text=True).stdout
    print(f"toolchain: {version}, {ansible.splitlines()[0] if ansible else 'ansible ?'}, collections in {coll}")


if __name__ == "__main__":
    main()
