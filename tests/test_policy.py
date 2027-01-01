"""Repository rules (CLAUDE.md "No shell scripts"): automation is Ansible with
native modules, networking is nmstate, helpers are Python.

- no shell scripts: no *.sh or *.sh.j2 file, no sh/bash shebang;
- no shell, raw or script tasks, and no nmcli, in the playbooks;
- every command task says why no module fits (# noqa: ... -- <reason>);
- every workflow run: is a single command (the logic lives in tools/ci.py).
"""
import re
import subprocess
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
PLAYBOOK_DIRS = ("ansible", "lab", "bootc")
SHELL_SHEBANG = re.compile(r"^#!.*\b(?:ba|z|k|da)?sh\b")
# Module names are fully qualified (ansible-lint's fqcn rule), which also
# keeps module parameters named 'command' (libvirt, podman) out of the match.
SHELL_TASK = re.compile(r"^\s*(?:-\s+)?ansible\.(?:builtin|legacy)\.(?:shell|raw|script):")
COMMAND_TASK = re.compile(r"^\s*(?:-\s+)?ansible\.(?:builtin|legacy)\.command:")
NOQA_REASON = re.compile(r"#\s*noqa:\s*[\w\-\[\], ]+\s--\s+\S")
GH_EXPR = re.compile(r"\$\{\{.*?\}\}", re.S)


def repo_files():
    """Tracked files plus new, not ignored ones (the working tree as it would be committed)."""
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                         cwd=REPO, capture_output=True, text=True, check=True).stdout
    return [REPO / p for p in out.splitlines() if (REPO / p).is_file()]


def playbook_yaml():
    return [p for p in repo_files() if p.suffix in (".yml", ".yaml")
            and p.relative_to(REPO).parts[0] in PLAYBOOK_DIRS]


def code_lines(path):
    """(number, line) for lines that aren't comments."""
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.lstrip().startswith("#"):
            yield n, line


def test_no_shell_scripts():
    bad = []
    for p in repo_files():
        rel = p.relative_to(REPO)
        if p.name.endswith((".sh", ".sh.j2", ".bash")):
            bad.append(f"{rel}: shell script")
            continue
        try:
            first = p.open("rb").readline(200).decode("utf-8", "replace")
        except OSError:
            continue
        if SHELL_SHEBANG.match(first):
            bad.append(f"{rel}: shell shebang")
    assert not bad, "shell scripts are not allowed (use Ansible modules or Python):\n" + "\n".join(bad)


def test_no_shell_tasks_or_nmcli():
    bad = []
    for p in playbook_yaml() + [p for p in repo_files() if p.name.endswith(".j2")
                                and p.relative_to(REPO).parts[0] in PLAYBOOK_DIRS]:
        for n, line in code_lines(p):
            if p.suffix in (".yml", ".yaml") and SHELL_TASK.match(line):
                bad.append(f"{p.relative_to(REPO)}:{n}: shell/raw/script task")
            if re.search(r"\bnmcli\b", line):
                bad.append(f"{p.relative_to(REPO)}:{n}: nmcli (use an nmstate state file, role nmstate)")
    assert not bad, "\n".join(bad)


def test_command_tasks_give_a_reason():
    bad = [f"{p.relative_to(REPO)}:{n}" for p in playbook_yaml() for n, line in code_lines(p)
           if COMMAND_TASK.match(line) and not NOQA_REASON.search(line)]
    assert not bad, ("command tasks need '# noqa: command-instead-of-module -- <why no module fits>' "
                     "on the module line:\n" + "\n".join(bad))


def test_workflow_runs_are_single_commands():
    wf = yaml.safe_load((REPO / ".github/workflows/validate.yml").read_text())
    bad = []
    for job, spec in wf["jobs"].items():
        for step in spec.get("steps", []):
            run = step.get("run")
            if run is None:
                continue
            cmd = GH_EXPR.sub("EXPR", run).strip()
            if "\n" in cmd or re.search(r"[;|&]|\$\(|`", cmd):
                bad.append(f"{job}: {step.get('name', step.get('id', '?'))}")
    assert not bad, "workflow run: steps must be one command (put logic in tools/ci.py):\n" + "\n".join(bad)


def test_policy_catches_violations(tmp_path):
    assert SHELL_SHEBANG.match("#!/bin/bash\n") and SHELL_SHEBANG.match("#!/usr/bin/env sh\n")
    assert not SHELL_SHEBANG.match("#!/usr/bin/env python3\n") and not SHELL_SHEBANG.match("#!/usr/bin/python3 -sS\n")
    assert SHELL_TASK.match("      ansible.builtin.shell: ls") and SHELL_TASK.match("- ansible.legacy.raw: ls")
    assert not COMMAND_TASK.match("        command: list_vms")  # a libvirt module parameter
    assert COMMAND_TASK.match("  ansible.builtin.command:  # noqa: command-instead-of-module")
    assert not NOQA_REASON.search("ansible.builtin.command: ls  # noqa: command-instead-of-module")
    assert NOQA_REASON.search("ansible.builtin.command:  # noqa: command-instead-of-module -- no module")
