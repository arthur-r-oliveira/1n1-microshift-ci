#!/bin/bash
# Prepare the CI toolchain on a self-hosted runner: a Python >= 3.12 venv with
# pinned ansible-core/ansible-lint/yamllint plus the pinned collections, cached
# under ~/.cache/1n1-ci keyed by the requirement files. In GitHub Actions the
# venv and collections are exported to later steps of the job.
set -euo pipefail
cd "$(dirname "$0")/.."

PY=""
for c in python3.14 python3.13 python3.12; do
  if command -v "$c" >/dev/null; then PY=$c; break; fi
done
[ -n "$PY" ] || { echo "Python >= 3.12 is required (dnf install python3.12)" >&2; exit 1; }

key=$(cat requirements-ci.txt ansible/requirements.yml | sha256sum | cut -c1-12)
base=${XDG_CACHE_HOME:-$HOME/.cache}/1n1-ci
venv=$base/venv-$PY-$key
coll=$base/collections-$key

if [ ! -x "$venv/bin/ansible-playbook" ]; then
  "$PY" -m venv "$venv"
  "$venv/bin/pip" install -q --upgrade pip
  "$venv/bin/pip" install -q -r requirements-ci.txt
fi
if [ ! -d "$coll/ansible_collections/community/general" ] || [ ! -d "$coll/ansible_collections/ansible/posix" ]; then
  # Restrict the lookup to $coll, or galaxy skips collections found elsewhere.
  ANSIBLE_COLLECTIONS_PATH="$coll" "$venv/bin/ansible-galaxy" collection install -r ansible/requirements.yml -p "$coll"
fi

if [ -n "${GITHUB_PATH:-}" ]; then
  echo "$venv/bin" >> "$GITHUB_PATH"
  echo "ANSIBLE_COLLECTIONS_PATH=$coll" >> "$GITHUB_ENV"
fi
echo "toolchain: $("$venv/bin/python" --version), $("$venv/bin/ansible" --version | head -1), collections in $coll"
