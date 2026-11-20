#!/usr/bin/env bash
# Build the image-mode node: bootc container image, then a qcow2 disk with
# bootc-image-builder. Run on an entitled RHEL 9 host (the bastion VM).
#
#   PULL_SECRET_FILE=~/pull-secret.json bootc/build.sh            # MicroShift 4.22
#   MICROSHIFT_VERSION=5.0 PULL_SECRET_FILE=... bootc/build.sh    # if the repo exists
#   EMBED_IMAGES=false ...                                        # faster, pulls at runtime
set -euo pipefail
cd "$(dirname "$0")/.."
: "${PULL_SECRET_FILE:?set PULL_SECRET_FILE to the pull secret path}"
V=${MICROSHIFT_VERSION:-4.22}
TAG=localhost/ushift-bootc:$V
[[ -f bootc/config.toml ]] || { echo "copy bootc/config.toml.example to bootc/config.toml first" >&2; exit 1; }

repo="rhocp-$V-for-rhel-9-$(uname -m)-rpms"
if ! sudo subscription-manager repos --list 2>/dev/null | grep -q "Repo ID: *$repo\$"; then
  echo "repository $repo is not available to this subscription: MicroShift $V can't be built on RHEL 9" >&2
  exit 1
fi

# Embedding images runs podman inside the build: it needs these privileges.
sudo podman build -f bootc/Containerfile -t "$TAG" \
  --build-arg MICROSHIFT_VERSION="$V" --build-arg EMBED_IMAGES="${EMBED_IMAGES:-true}" \
  --secret id=pullsecret,src="$PULL_SECRET_FILE" \
  --cap-add=all --security-opt label=type:container_runtime_t --device /dev/fuse .

mkdir -p _build
sudo podman run --rm --privileged --pull=newer --security-opt label=type:unconfined_t \
  -v ./bootc/config.toml:/config.toml:ro -v ./_build:/output \
  -v /var/lib/containers/storage:/var/lib/containers/storage \
  registry.redhat.io/rhel9/bootc-image-builder:latest --type qcow2 --rootfs xfs "$TAG"
echo "qcow2: _build/qcow2/disk.qcow2 (copy it to the KVM host; lab/kvm/lab.sh up with NODE_IMAGE=...)"
