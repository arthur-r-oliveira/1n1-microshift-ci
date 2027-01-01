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
| Console user | none from `site.yml` (root by SSH key); the KVM lab's cloud-init adds `redhat` | `redhat`: SSH key and password hash from `bootc/config.toml.j2`, sudo without a password |

The PLC still installs `asyncua` from PyPI at start, so a node isn't fully offline.

**The `redhat` user.** bootc-image-builder creates it from `bootc/config.toml.j2`, which `bootc/bootc.yml` renders into `_build/config.toml` (mode 0600) and removes after the build. It gets group `wheel`, the public key `bootc_user_key` (default: the lab key `~/.config/ushift-lab/id_ed25519.pub`, else `~/.ssh/id_ed25519.pub`, else `~/.ssh/id_rsa.pub`) and a SHA-512 crypt hash of `BOOTC_USER_PASS`, taken from the environment or else from that one line of the repo's `.env`. Only the hash reaches the qcow2; the container image has no password. The image gives `redhat` sudo without a password (`/etc/sudoers.d/redhat`).

The cloud-init seed that `lab/kvm/lab.yml` writes for every lab VM, package or image mode, declares the same user: group `wheel`, sudo without a password, the lab key, and the same `BOOTC_USER_PASS` as a SHA-512 hash. The password is for the VM console (`virsh console`) and local login: password SSH stays off (`ssh_pwauth: false` in the seed). Without `BOOTC_USER_PASS`, `redhat` logs in with its key only. Changing the password in the qcow2 needs a new qcow2 (or `passwd` on the node, which a rebuild from the image discards).

## Versions

- **Default:** RHEL 9.8 (`rhel9/rhel-bootc:9.8`) with MicroShift 4.22.
- **MicroShift 5.0:** pass `-e microshift_version=5.0` (or set `MICROSHIFT_VERSION=5.0`). `bootc/bootc.yml -t build` checks first that `rhocp-5.0-for-rhel-9-x86_64-rpms` is available to the subscription. If it isn't (for example because 5.0 ships for RHEL 10 only), it stops, and you stay on 4.22.

## Steps: build on the workstation (no bastion)

This is the path used on 19 Nov 2026, then with shell scripts that `bootc/bootc.yml` has since replaced. It needs the activation key in `~/.config/ushift-lab/rhsm.env` and a working pull secret. The build registers with the key, installs, then unregisters, so no registration is left in the image.

```bash
export REGISTRY_AUTH_FILE=~/.config/ushift-lab/auth.json   # pull secret, mode 0600
podman build -f bootc/Containerfile -t localhost/ushift-bootc:4.22 \
  --build-arg EMBED_IMAGES=false --secret id=rhsm,src=$HOME/.config/ushift-lab/rhsm.env .
ansible-playbook bootc/bootc.yml -t disk -K   # copies the image to root's storage, runs bootc-image-builder as root
ansible-playbook -i lab/kvm/inventory.yml lab/kvm/lab.yml -t up -e node_image=$PWD/_build/qcow2/disk.qcow2
```

`-t disk` uses `~/.config/ushift-lab/auth.json` for bootc-image-builder's pull when it exists, and takes another image with `-e bootc_image=<name>`. The rootless build took about 15 minutes and produced a 2.86 GB image (RHEL 9.8, MicroShift 4.22.20, GitOps 1.21). `bootc container lint` passed 9 checks, with 4 warnings about leftover files in `/run`, `/var/log` and `/var`. `EMBED_IMAGES=true` needs the privileged build of `bootc/bootc.yml -t build`.

## Steps: build on a RHEL bastion

1. **Bastion.** It's an entitled RHEL 9.8 build host, needed for `EMBED_IMAGES=true` (privileged build) or without an activation key. Run `ansible-playbook -i lab/kvm/inventory.yml lab/kvm/lab.yml -t bastion`. It needs the same image, `rhsm.env` and libvirt access as the node VMs, and comes with podman, git and ansible-core.
2. **Copy this repo, the pull secret and the lab's public key to the bastion:**
   ```bash
   S="-F $HOME/.config/ushift-lab/ssh_config"   # the lab's SSH config (ushift-* aliases)
   git archive HEAD | ssh $S ushift-bastion 'mkdir -p ushift && tar -C ushift -x'
   (set -a; . ./.env; printf '%s' "$PULL_SECRET") | ssh $S ushift-bastion 'umask 077; cat > pull-secret.json'
   grep '^BOOTC_USER_PASS=' .env | ssh $S ushift-bastion 'umask 077; cat > ushift/.env'   # redhat's password, nothing else
   ssh $S ushift-bastion 'mkdir -p .config/ushift-lab' && scp $S ~/.config/ushift-lab/id_ed25519.pub ushift-bastion:.config/ushift-lab/
   ```
   The bastion has no key pair of its own, so `bootc_user_key` finds the lab key there (or pass `-e bootc_user_key=<path>`).
3. **Build** on the bastion. This takes about 20–40 minutes with embedded images:
   ```bash
   ssh $S ushift-bastion
   cd ushift && ansible-galaxy collection install -r ansible/requirements.yml   # containers.podman
   ansible-playbook bootc/bootc.yml -t build -e pull_secret_file=~/pull-secret.json   # -e microshift_version=5.0 to try 5.0
   ```
4. **Fetch the qcow2 and boot the nodes from it** on the workstation:
   ```bash
   L="ansible-playbook -i lab/kvm/inventory.yml lab/kvm/lab.yml"
   scp $S ushift-bastion:ushift/_build/qcow2/disk.qcow2 ~/Downloads/ushift-bootc.qcow2
   $L -t down                                             # if package-mode nodes exist
   $L -t up -e node_image=$HOME/Downloads/ushift-bootc.qcow2
   $L -t deploy && $L -t test -e '{"lab_test_args": ["--only", "static,edge"]}'
   ```
5. **Check** on a node: `bootc status`, `cat /etc/redhat-release` (9.8), and `microshift version`.

## Files

| File | Purpose |
|---|---|
| `bootc/Containerfile` | rhel-bootc + MicroShift, GitOps, keepalived, cloud-init; embeds the release images and `bootc/embed-images.txt`; ends with `bootc container lint` |
| `bootc/embed-images.txt` | App images to embed (HI python runtime and builder) |
| `bootc/config.toml.j2` | bootc-image-builder user `redhat` (key, `wheel`, hashed `BOOTC_USER_PASS`) and root size; rendered into `_build/config.toml` (mode 0600) and removed after the build |
| `bootc/bootc.yml` | Tag `build`, on the bastion: checks the rhocp repository, builds the image as root (with the privileges embedding needs), then bootc-image-builder → `_build/qcow2/disk.qcow2`. Tag `disk`, on the workstation: copies a rootless-built image to root's storage and runs bootc-image-builder. `-K` when sudo asks for a password |
| `lab/kvm/lab.yml` | Tag `bastion`, and tag `up` with `-e node_image=<qcow2>` (no RHSM registration for image-mode nodes) |
