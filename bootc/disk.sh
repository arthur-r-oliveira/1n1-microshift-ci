#!/usr/bin/env bash
# Turn a bootc image built rootless (podman build, no sudo) into a qcow2 with
# bootc-image-builder, which has to run as root. For hosts without the RHEL
# bastion, e.g. a Fedora workstation; bootc/build.sh does both steps on the
# bastion.
#
#   sudo bootc/disk.sh [image]   # default localhost/ushift-bootc:4.22
#
# Reads the registry auth from ~/.config/ushift-lab/auth.json of the invoking
# user; writes _build/qcow2/disk.qcow2 owned by that user.
set -euo pipefail
[[ $EUID -eq 0 && -n ${SUDO_USER:-} ]] || { echo "run with sudo" >&2; exit 1; }
cd "$(dirname "$0")/.."
IMAGE=${1:-localhost/ushift-bootc:4.22}
HOME_U=$(getent passwd "$SUDO_USER" | cut -d: -f6)
AUTH=$HOME_U/.config/ushift-lab/auth.json
[[ -f bootc/config.toml ]] || { echo "bootc/config.toml missing (copy config.toml.example)" >&2; exit 1; }

echo "copying $IMAGE from $SUDO_USER's storage to root's"
sudo -u "$SUDO_USER" podman save --format oci-archive "$IMAGE" | podman load -q
mkdir -p _build
podman run --rm --privileged --pull=newer --authfile "$AUTH" \
  --security-opt label=type:unconfined_t \
  -v ./bootc/config.toml:/config.toml:ro -v ./_build:/output \
  -v /var/lib/containers/storage:/var/lib/containers/storage \
  registry.redhat.io/rhel9/bootc-image-builder:latest --type qcow2 --rootfs xfs "$IMAGE"
chown -R "$SUDO_USER:" _build
echo "qcow2: $(pwd)/_build/qcow2/disk.qcow2"
