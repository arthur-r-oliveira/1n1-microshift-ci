# Image mode (bootc) nodes

An alternative to package-mode provisioning: the node OS, MicroShift, keepalived and, optionally, every container image ship as one bootc image. The pattern follows [bootc-embedded-containers](https://github.com/arthur-r-oliveira/bootc-embedded-containers) (physically bound images). The CI lab still runs package mode; this path runs in the local KVM lab ([OPERATIONS.md §7](OPERATIONS.md)).

## What changes and what doesn't

| Step | Package mode | Image mode |
|---|---|---|
| Repos, `dnf install` (MicroShift, GitOps, keepalived, tcpdump) | `site.yml` | In the image (`bootc/Containerfile`); `site.yml` only checks they are there |
| `/home` → `/var/home` | `storage.yml` | Already so on image mode; skipped |
| IPv6 kernel argument | `grubby` in `site.yml` | Skipped (the image doesn't set `ipv6.disable`) |
| Container images | Pulled at first start | Embedded in `/usr/lib/containers/storage` (CRI-O additional image store), with `EMBED_IMAGES=true` |
| Per-node config: VIPs, peers, LVMS, partitioning, `config.yaml` | `site.yml` | `site.yml` (unchanged: `/etc` is writable and kept across updates) |
| Updates | `dnf` | `bootc switch` / `bootc upgrade` (atomic, with rollback) |

The PLC still installs `asyncua` from PyPI at start, so a node isn't fully offline.

## Versions

- **Default:** RHEL 9.8 (`rhel9/rhel-bootc:9.8`) with MicroShift 4.22.
- **MicroShift 5.0:** set `MICROSHIFT_VERSION=5.0`. `bootc/build.sh` checks first that `rhocp-5.0-for-rhel-9-<arch>-rpms` is available to the subscription. If it isn't (for example because 5.0 ships for RHEL 10 only), it stops, and you stay on 4.22.

## Steps: build on the workstation (no bastion)

This is the path used on 19 Nov 2026. It needs the activation key in `~/.config/ushift-lab/rhsm.env` and a working pull secret. The build registers with the key, installs, then unregisters, so no registration is left in the image.

```bash
export REGISTRY_AUTH_FILE=~/.config/ushift-lab/auth.json   # pull secret, mode 0600
podman build -f bootc/Containerfile -t localhost/ushift-bootc:4.22 \
  --build-arg EMBED_IMAGES=false --secret id=rhsm,src=$HOME/.config/ushift-lab/rhsm.env .
cp bootc/config.toml.example bootc/config.toml            # add your public key
sudo bootc/disk.sh                                         # bootc-image-builder must run as root
NODE_IMAGE=_build/qcow2/disk.qcow2 lab/kvm/lab.sh up
```

The rootless build took about 15 minutes and produced a 2.86 GB image (RHEL 9.8, MicroShift 4.22.20, GitOps 1.21). `bootc container lint` passed 9 checks, with 4 warnings about leftover files in `/run`, `/var/log` and `/var`. `EMBED_IMAGES=true` needs the privileged build from `bootc/build.sh`.

## Steps: build on a RHEL bastion

1. **Bastion.** It's an entitled RHEL 9.8 build host, needed for `EMBED_IMAGES=true` (privileged build) or without an activation key. Run `lab/kvm/lab.sh bastion`. It needs the same image, `rhsm.env` and libvirt access as the node VMs.
2. **Copy this repo and the pull secret to the bastion:**
   ```bash
   export PATH=~/.config/ushift-lab/bin:$PATH        # lab ssh/scp wrappers
   git archive HEAD | ssh ushift-bastion 'mkdir -p ushift && tar -C ushift -x'
   (set -a; . ./.env; printf '%s' "$PULL_SECRET") | ssh ushift-bastion 'umask 077; cat > pull-secret.json'
   ```
3. **Build** on the bastion. This takes about 20–40 minutes with embedded images:
   ```bash
   ssh ushift-bastion
   cd ushift && cp bootc/config.toml.example bootc/config.toml   # add your public key
   PULL_SECRET_FILE=~/pull-secret.json bootc/build.sh             # MICROSHIFT_VERSION=5.0 to try 5.0
   ```
4. **Fetch the qcow2 and boot the nodes from it** on the workstation:
   ```bash
   scp ushift-bastion:ushift/_build/qcow2/disk.qcow2 ~/Downloads/ushift-bootc.qcow2
   lab/kvm/lab.sh down                                   # if package-mode nodes exist
   NODE_IMAGE=~/Downloads/ushift-bootc.qcow2 lab/kvm/lab.sh up
   lab/kvm/lab.sh deploy && lab/kvm/lab.sh test --only static,edge
   ```
5. **Check** on a node: `bootc status`, `cat /etc/redhat-release` (9.8), and `microshift version`.

## Files

| File | Purpose |
|---|---|
| `bootc/Containerfile` | rhel-bootc + MicroShift, GitOps, keepalived, cloud-init; embeds the release images and `bootc/embed-images.txt`; ends with `bootc container lint` |
| `bootc/embed-images.txt` | App images to embed (HI python runtime and builder) |
| `bootc/config.toml.example` | bootc-image-builder user and root size; copy to `bootc/config.toml` (git-ignored) |
| `bootc/build.sh` | On the bastion: `podman build` (with the privileges embedding needs), then bootc-image-builder → `_build/qcow2/disk.qcow2` |
| `bootc/disk.sh` | On the workstation: copies a rootless-built image to root's storage and runs bootc-image-builder (`sudo`) |
| `lab/kvm/lab.sh` | `bastion`, and `up` with `NODE_IMAGE` (no RHSM registration for image-mode nodes) |
