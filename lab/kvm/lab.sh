#!/usr/bin/env bash
# Local 1+1 MicroShift lab on this KVM workstation (Fedora), for running the
# CI tests (including the edge-collapse test T25) without the CI lab.
#
#   lab/kvm/lab.sh up          # network + two RHEL 9.8 node VMs (package mode)
#   NODE_IMAGE=disk.qcow2 lab/kvm/lab.sh up   # nodes from a bootc qcow2 (image mode)
#   lab/kvm/lab.sh nets        # replication, island and PRP LAN A/B networks; hot-plugs the NICs into the nodes
#   lab/kvm/lab.sh clients     # one small OPC-UA client VM per island (T26, client-side failover)
#   lab/kvm/lab.sh bastion     # RHEL 9.8 build host for bootc images (user-docs/IMAGE-MODE.md)
#   lab/kvm/lab.sh deploy      # storage.yml + site.yml from this checkout
#   lab/kvm/lab.sh test [args] # tools/run_tests.py (default: --extras), then publish locally
#   lab/kvm/lab.sh dashboard   # serve the local dashboard on 127.0.0.1
#   lab/kvm/lab.sh offline     # single-file dashboard for Slack/Jira
#   lab/kvm/lab.sh rings [1 2 3]  # dump each defense ring's config on both nodes
#   lab/kvm/lab.sh watch       # one screen: nodes + pods, keys trigger the runaway app
#   lab/kvm/lab.sh cockpit     # Cockpit + PCP on both nodes (local lab only)
#   lab/kvm/lab.sh runner      # make this host the CI lab: GitHub runner (label ushift-lab)
#   lab/kvm/lab.sh down [--all] # remove the node and client VMs (--all: bastion and networks too)
#
# Inputs (never committed; see user-docs/OPERATIONS.md "Local KVM lab"):
#   RHEL_IMAGE   RHEL 9.8 KVM guest image (default ~/Downloads/rhel-9.8-x86_64-kvm.qcow2)
#   ~/.config/ushift-lab/rhsm.env   RHSM_ORG=... RHSM_ACTIVATION_KEY=...
#   PULL_SECRET  from the environment, or the repo's .env
#
# Everything the lab generates (SSH key, env file, seed ISOs) lives in
# ~/.config/ushift-lab; results in results/kvm and the site in site-kvm/
# (both git-ignored). Needs membership of the libvirt group.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/../.." && pwd)
STATE=${USHIFT_LAB_STATE:-$HOME/.config/ushift-lab}
export LIBVIRT_DEFAULT_URI=qemu:///system
NET=${LAB_NET:-ushift}
POOL=${LAB_POOL:-ushift}
SUBNET=${LAB_SUBNET:-192.168.150}      # /24 on a NAT bridge private to this host
VIP=${LAB_VIP:-$SUBNET.10}
RHEL_IMAGE=${RHEL_IMAGE:-$HOME/Downloads/rhel-9.8-x86_64-kvm.qcow2}
NODE_IMAGE=${NODE_IMAGE:-$RHEL_IMAGE}
IMAGE_MODE=$([[ $NODE_IMAGE != "$RHEL_IMAGE" ]] && echo 1 || echo 0)
VCPUS=${LAB_VCPUS:-4}
MEMORY_MB=${LAB_MEMORY_MB:-16384}
ROOT_GB=${LAB_ROOT_GB:-120}
APPS_GB=${LAB_APPS_GB:-40}
DASHBOARD_PORT=${LAB_DASHBOARD_PORT:-8088}
NODES=(node01 node02)

CLIENTS=(client-a client-b)
CLIENT_MEMORY_MB=${LAB_CLIENT_MEMORY_MB:-1536}

declare -A IP=([node01]=$SUBNET.11 [node02]=$SUBNET.12 [bastion]=$SUBNET.5 [client-a]=$SUBNET.31 [client-b]=$SUBNET.32)
declare -A MAC=([node01]=52:54:00:15:00:11 [node02]=52:54:00:15:00:12 [bastion]=52:54:00:15:00:05
                [client-a]=52:54:00:15:00:31 [client-b]=52:54:00:15:00:32)
declare -A VIPMAC=([node01]=52:54:00:15:00:21 [node02]=52:54:00:15:00:22)

# Extra isolated networks (no host address, no NAT), for client-side failover
# (T26): replication between the nodes, and one client network per island.
# Both nodes sit on both island networks (their own island plus the cross
# link), so a split is a real link cut: virsh domif-setlink, no iptables.
# Nodes get .11/.12 on each (Ansible role lab_nets), island clients .21/.22.
# prpa/prpb: the two independent LANs of a PRP pair (IEC 62439-3, role prp);
# the nodes' prp0 sits on both and gets .11/.12 in PRP_NET, for T27's own
# traffic. LAB_PRP_ENABLED=false writes PRP_ENABLED=false (no prp0).
EXTRA_NETS=(repl isla islb prpa prpb)
declare -A NET_PREFIX=([repl]=${LAB_REPL_NET:-192.168.151} [isla]=${LAB_ISLA_NET:-192.168.152}
                       [islb]=${LAB_ISLB_NET:-192.168.153})
PRP_PREFIX=${LAB_PRP_NET:-192.168.154}
declare -A NET_BRIDGE=([repl]=virbr-usrepl [isla]=virbr-usisla [islb]=virbr-usislb
                       [prpa]=virbr-usprpa [prpb]=virbr-usprpb)
nic_mac() { # node|client net -> MAC of that VM's NIC on that network
  local id; case $2 in repl) id=1 ;; isla) id=2 ;; islb) id=3 ;; prpa) id=4 ;; prpb) id=5 ;; esac
  case $1 in node01) echo "52:54:00:15:0$id:11" ;; node02) echo "52:54:00:15:0$id:12" ;;
             client-a) echo "52:54:00:15:02:21" ;; client-b) echo "52:54:00:15:03:22" ;; esac
}
declare -A CLIENT_NET=([client-a]=isla [client-b]=islb)
declare -A CLIENT_OCTET=([client-a]=21 [client-b]=22)

die() { echo "lab: $*" >&2; exit 1; }
log() { echo "lab: $*"; }

# ssh/scp wrappers with the lab's own config, first on PATH for Ansible and
# run_tests.py; the user's ~/.ssh/config is left alone.
lab_path() {
  mkdir -p "$STATE/bin"
  for tool in ssh scp; do
    printf '#!/bin/sh\nexec /usr/bin/%s -F "%s/ssh_config" "$@"\n' "$tool" "$STATE" > "$STATE/bin/$tool"
    chmod 0755 "$STATE/bin/$tool"
  done
  [[ -x $REPO/.venv/bin/python ]] && PATH="$REPO/.venv/bin:$PATH"
  export PATH="$STATE/bin:$PATH"
}

need_libvirt() {
  virsh uri >/dev/null 2>&1 || die "cannot reach $LIBVIRT_DEFAULT_URI: enable virtqemud and join the libvirt group (see OPERATIONS.md)"
}

ensure_key() {
  mkdir -p "$STATE" && chmod 0700 "$STATE"
  [[ -f $STATE/id_ed25519 ]] || ssh-keygen -q -t ed25519 -N '' -C ushift-lab -f "$STATE/id_ed25519"
  {
    for n in "${NODES[@]}" bastion "${CLIENTS[@]}"; do
      printf 'Host ushift-%s\n  HostName %s\n' "$n" "${IP[$n]}"
    done
    printf 'Host *\n  User root\n  IdentityFile %s/id_ed25519\n  IdentitiesOnly yes\n' "$STATE"
    printf '  StrictHostKeyChecking no\n  UserKnownHostsFile %s/known_hosts\n  LogLevel ERROR\n' "$STATE"
  } > "$STATE/ssh_config"
}

ensure_network() {
  virsh net-info "$NET" >/dev/null 2>&1 && return
  local hosts=""
  for n in "${NODES[@]}" bastion; do hosts+="<host mac='${MAC[$n]}' name='ushift-$n' ip='${IP[$n]}'/>"; done
  virsh net-define /dev/stdin <<EOF
<network>
  <name>$NET</name>
  <forward mode='nat'/>
  <bridge name='virbr-$NET' stp='on' delay='0'/>
  <ip address='$SUBNET.1' netmask='255.255.255.0'>
    <dhcp>
      <range start='$SUBNET.100' end='$SUBNET.200'/>
      $hosts
    </dhcp>
  </ip>
</network>
EOF
  virsh net-autostart "$NET" && virsh net-start "$NET"
}

ensure_extra_networks() {
  local x
  for x in "${EXTRA_NETS[@]}"; do
    virsh net-info "$NET-$x" >/dev/null 2>&1 && continue
    # Isolated L2 segment: no <ip>, so the host has no address on it and
    # libvirt neither routes nor NATs it.
    virsh net-define /dev/stdin <<NETXML
<network>
  <name>$NET-$x</name>
  <bridge name='${NET_BRIDGE[$x]}' stp='on' delay='0'/>
</network>
NETXML
    virsh net-autostart "$NET-$x" && virsh net-start "$NET-$x"
  done
  # Mgmt DHCP reservations for the client VMs (networks defined before them lack these).
  local c
  for c in "${CLIENTS[@]}"; do
    virsh net-dumpxml "$NET" | grep -q "${MAC[$c]}" && continue
    virsh net-update "$NET" add-last ip-dhcp-host \
      "<host mac='${MAC[$c]}' name='ushift-$c' ip='${IP[$c]}'/>" --live --config >/dev/null
  done
}

has_nic() { virsh domiflist "$1" | grep -qi "$2"; }

# Replication and island NICs for the nodes, hot-plugged (no rebuild). New
# NICs get the next ethN names in the RHEL guest image, in attach order.
cmd_nets() {
  need_libvirt
  ensure_key; ensure_network; ensure_extra_networks
  local n x live
  for n in "${NODES[@]}"; do
    live=()
    [[ $(virsh domstate "ushift-$n") == running ]] && live=(--live)
    for x in "${EXTRA_NETS[@]}"; do
      has_nic "ushift-$n" "$(nic_mac "$n" "$x")" && continue
      virsh attach-interface "ushift-$n" network "$NET-$x" --mac "$(nic_mac "$n" "$x")" --model virtio \
        --persistent "${live[@]}" >/dev/null
      log "ushift-$n: NIC on $NET-$x"
    done
  done
  lab_path
  write_env
  log "nets ready. Next: lab/kvm/lab.sh clients, then lab/kvm/lab.sh deploy (role lab_nets sets the addresses)"
}

# One small client VM per island (OPC-UA DualWatcher, T26): a mgmt NIC for SSH
# and packages, and a NIC on its island network with a static address.
cmd_clients() {
  need_libvirt
  [[ -f $RHEL_IMAGE ]] || die "RHEL 9.8 KVM guest image not found at $RHEL_IMAGE (set RHEL_IMAGE)"
  [[ -f $STATE/rhsm.env ]] || die "missing $STATE/rhsm.env (RHSM_ORG, RHSM_ACTIVATION_KEY)"
  ensure_key; ensure_network; ensure_extra_networks; ensure_pool
  upload "$RHEL_IMAGE" rhel-9.8-base.qcow2 qcow2
  local c
  for c in "${CLIENTS[@]}"; do
    if virsh dominfo "ushift-$c" >/dev/null 2>&1; then log "ushift-$c exists"; continue; fi
    virsh vol-create-as "$POOL" "ushift-$c.qcow2" 20G --format qcow2 \
      --backing-vol rhel-9.8-base.qcow2 --backing-vol-format qcow2 >/dev/null
    upload "$(seed_iso "$c" 1 python3.12 python3.12-pip)" "ushift-$c-seed.iso" raw
    virt-install --name "ushift-$c" --osinfo rhel9.7 --import --noautoconsole \
      --vcpus 1 --cpu host-passthrough --memory "$CLIENT_MEMORY_MB" --machine q35 --boot uefi \
      --disk "vol=$POOL/ushift-$c.qcow2,bus=virtio" \
      --disk "vol=$POOL/ushift-$c-seed.iso,device=cdrom,bus=sata" \
      --network "network=$NET,mac=${MAC[$c]},model=virtio" \
      --network "network=$NET-${CLIENT_NET[$c]},mac=$(nic_mac "$c" "${CLIENT_NET[$c]}"),model=virtio" \
      --graphics none --rng /dev/urandom
  done
  lab_path
  for c in "${CLIENTS[@]}"; do
    log "waiting for ushift-$c (cloud-init, RHSM registration, python3.12)"
    for _ in $(seq 120); do ssh -o ConnectTimeout=5 "ushift-$c" 'cloud-init status --wait >/dev/null; true' 2>/dev/null && break; sleep 5; done
    local x=${CLIENT_NET[$c]}
    # Island NIC: static, no gateway (the mgmt NIC keeps the default route);
    # the asyncua version the tests pin, in a venv run_tests.py uses.
    ssh "ushift-$c" bash -s -- "$(nic_mac "$c" "$x")" "${NET_PREFIX[$x]}.${CLIENT_OCTET[$c]}/24" <<'CLIENTSETUP' \
      || die "client setup failed on ushift-$c"
set -e
mac=$1 addr=$2
dev=$(ip -o link | awk -F': ' -v m="$mac" 'index($0, m) {print $2}')
[ -n "$dev" ] || { echo "no NIC with $mac" >&2; exit 1; }
nmcli -t -f NAME,DEVICE connection show | awk -F: -v d="$dev" '$2 == d && $1 != "island" {print $1}' |
  while read -r n; do nmcli connection delete "$n" >/dev/null; done
nmcli connection show island >/dev/null 2>&1 || nmcli connection add type ethernet con-name island ifname "$dev"   ipv4.method manual ipv4.addresses "$addr" ipv4.never-default yes ipv6.method disabled >/dev/null
nmcli connection up island >/dev/null
[ -x /opt/opcua-client/bin/python ] || python3.12 -m venv /opt/opcua-client
/opt/opcua-client/bin/pip install -q 'asyncua==2.1.0'
CLIENTSETUP
    virsh autostart "ushift-$c" >/dev/null
  done
  write_env
  log "clients ready (ushift-client-a on island A, ushift-client-b on island B)"
}

ensure_pool() {
  virsh pool-info "$POOL" >/dev/null 2>&1 && return
  virsh pool-define-as "$POOL" dir --target "/var/lib/libvirt/images/$POOL"
  virsh pool-build "$POOL" && virsh pool-autostart "$POOL" && virsh pool-start "$POOL"
}

upload() { # file volume format
  local size; size=$(stat -c %s "$1")
  virsh vol-info --pool "$POOL" "$2" >/dev/null 2>&1 && return
  virsh vol-create-as "$POOL" "$2" "$size" --format "$3" >/dev/null
  virsh vol-upload --pool "$POOL" "$2" "$1"
}

seed_iso() { # vm register(0|1) [packages...] -> path of its cloud-init NoCloud ISO
  local n=$1 register=$2 dir="$STATE/seed-$1"
  shift 2
  if [[ $register == 1 ]]; then
    # shellcheck disable=SC1091
    source "$STATE/rhsm.env"
    [[ -n ${RHSM_ORG:-} && -n ${RHSM_ACTIVATION_KEY:-} ]] || die "RHSM_ORG and RHSM_ACTIVATION_KEY must be set in $STATE/rhsm.env"
  fi
  mkdir -p "$dir" && chmod 0700 "$dir"
  printf 'instance-id: ushift-%s\nlocal-hostname: ushift-%s\n' "$n" "$n" > "$dir/meta-data"
  cat > "$dir/user-data" <<EOF
#cloud-config
disable_root: false
ssh_pwauth: false
users:
  - name: root
    ssh_authorized_keys:
      - $(cat "$STATE/id_ed25519.pub")
growpart:
  mode: auto
  devices: ["/"]
EOF
  if [[ $register == 1 ]]; then
    printf 'rh_subscription:\n  org: "%s"\n  activation-key: "%s"\n' "$RHSM_ORG" "$RHSM_ACTIVATION_KEY" >> "$dir/user-data"
  fi
  if [[ $# -gt 0 ]]; then
    printf 'packages:\n' >> "$dir/user-data"
    printf '  - %s\n' "$@" >> "$dir/user-data"
  fi
  chmod 0600 "$dir/user-data"
  xorriso -as genisoimage -quiet -output "$dir/seed.iso" -volid cidata -joliet -rock \
    "$dir/user-data" "$dir/meta-data" 2>/dev/null
  echo "$dir/seed.iso"
}

cmd_up() {
  need_libvirt
  [[ -f $NODE_IMAGE ]] || die "node image not found at $NODE_IMAGE (set RHEL_IMAGE or NODE_IMAGE)"
  [[ $IMAGE_MODE == 1 || -f $STATE/rhsm.env ]] || die "missing $STATE/rhsm.env (RHSM_ORG, RHSM_ACTIVATION_KEY)"
  ensure_key; ensure_network; ensure_pool
  local base=rhel-9.8-base.qcow2
  [[ $IMAGE_MODE == 1 ]] && base="ushift-bootc-$(date -r "$NODE_IMAGE" +%Y%m%d%H%M).qcow2"
  upload "$NODE_IMAGE" "$base" qcow2
  for n in "${NODES[@]}"; do
    if virsh dominfo "ushift-$n" >/dev/null 2>&1; then log "ushift-$n exists"; continue; fi
    virsh vol-create-as "$POOL" "ushift-$n.qcow2" "${ROOT_GB}G" --format qcow2 \
      --backing-vol "$base" --backing-vol-format qcow2 >/dev/null
    # Blank second disk: storage.yml turns it into the 'apps' VG (Ring 2).
    virsh vol-create-as "$POOL" "ushift-$n-apps.raw" "${APPS_GB}G" --format raw >/dev/null
    upload "$(seed_iso "$n" $((1 - IMAGE_MODE)))" "ushift-$n-seed.iso" raw
    virt-install --name "ushift-$n" --osinfo rhel9.7 --import --noautoconsole \
      --vcpus "$VCPUS" --cpu host-passthrough --memory "$MEMORY_MB" --machine q35 --boot uefi \
      --disk "vol=$POOL/ushift-$n.qcow2,bus=virtio" \
      --disk "vol=$POOL/ushift-$n-apps.raw,bus=virtio" \
      --disk "vol=$POOL/ushift-$n-seed.iso,device=cdrom,bus=sata" \
      --network "network=$NET,mac=${MAC[$n]},model=virtio" \
      --network "network=$NET,mac=${VIPMAC[$n]},model=virtio" \
      --graphics none --rng /dev/urandom
  done
  lab_path
  for n in "${NODES[@]}"; do
    log "waiting for ushift-$n (cloud-init, RHSM registration)"
    for _ in $(seq 120); do ssh -o ConnectTimeout=5 "ushift-$n" 'cloud-init status --wait >/dev/null; true' 2>/dev/null && break; sleep 5; done
    [[ $IMAGE_MODE == 1 ]] || ssh "ushift-$n" 'subscription-manager status >/dev/null' \
      || die "ushift-$n is not registered (check rhsm.env)"
  done
  write_env
  log "up. Next: lab/kvm/lab.sh deploy"
}

cmd_bastion() {
  need_libvirt
  [[ -f $RHEL_IMAGE ]] || die "RHEL 9.8 KVM guest image not found at $RHEL_IMAGE (set RHEL_IMAGE)"
  [[ -f $STATE/rhsm.env ]] || die "missing $STATE/rhsm.env (RHSM_ORG, RHSM_ACTIVATION_KEY)"
  ensure_key; ensure_network; ensure_pool
  upload "$RHEL_IMAGE" rhel-9.8-base.qcow2 qcow2
  if ! virsh dominfo ushift-bastion >/dev/null 2>&1; then
    virsh vol-create-as "$POOL" ushift-bastion.qcow2 100G --format qcow2 \
      --backing-vol rhel-9.8-base.qcow2 --backing-vol-format qcow2 >/dev/null
    upload "$(seed_iso bastion 1 podman git jq xorriso ansible-core)" ushift-bastion-seed.iso raw
    virt-install --name ushift-bastion --osinfo rhel9.7 --import --noautoconsole \
      --vcpus 4 --cpu host-passthrough --memory 8192 --machine q35 --boot uefi \
      --disk "vol=$POOL/ushift-bastion.qcow2,bus=virtio" \
      --disk "vol=$POOL/ushift-bastion-seed.iso,device=cdrom,bus=sata" \
      --network "network=$NET,mac=${MAC[bastion]},model=virtio" --graphics none --rng /dev/urandom
  fi
  lab_path
  for _ in $(seq 120); do
    ssh -o ConnectTimeout=5 ushift-bastion 'cloud-init status --wait >/dev/null; true' 2>/dev/null && break
    sleep 5
  done
  ssh ushift-bastion 'subscription-manager status >/dev/null' || die "ushift-bastion is not registered (check rhsm.env)"
  log "bastion ready: $STATE/bin/ssh ushift-bastion (user-docs/IMAGE-MODE.md)"
}

write_env() {
  # The VIP NIC is the one with the second MAC; its name depends on PCI order.
  local vipnic
  vipnic=$(ssh ushift-node01 "ip -o link | awk -F': ' '/${VIPMAC[node01]}/ {print \$2}'")
  [[ -n $vipnic ]] || die "could not find the VIP NIC on ushift-node01"
  # Extra NICs (lab.sh nets): their names, which must match on both nodes.
  local extra="" x a b c
  for x in "${EXTRA_NETS[@]}"; do
    has_nic ushift-node01 "$(nic_mac node01 "$x")" || continue
    a=$(ssh ushift-node01 "ip -o link | awk -F': ' '/$(nic_mac node01 "$x")/ {print \$2}'")
    b=$(ssh ushift-node02 "ip -o link | awk -F': ' '/$(nic_mac node02 "$x")/ {print \$2}'")
    [[ -n $a && $a == "$b" ]] || die "$x NIC: names differ or are missing on the nodes ('$a' vs '$b'); re-run lab.sh nets"
    case $x in
      repl) extra+="REPL_IF=$a"$'\n'"REPL_NET=${NET_PREFIX[repl]}"$'\n' ;;
      isla) extra+="ISLAND_A_IF=$a"$'\n'"ISLAND_A_NET=${NET_PREFIX[isla]}"$'\n' ;;
      islb) extra+="ISLAND_B_IF=$a"$'\n'"ISLAND_B_NET=${NET_PREFIX[islb]}"$'\n' ;;
      prpa) extra+="PRP_IF_A=$a"$'\n'"PRP_NET=$PRP_PREFIX"$'\n'"PRP_ENABLED=${LAB_PRP_ENABLED:-true}"$'\n' ;;
      prpb) extra+="PRP_IF_B=$a"$'\n' ;;
    esac
  done
  for c in "${CLIENTS[@]}"; do
    virsh dominfo "ushift-$c" >/dev/null 2>&1 || continue
    case $c in client-a) extra+="CLIENT_A_HOST=ushift-client-a"$'\n' ;; client-b) extra+="CLIENT_B_HOST=ushift-client-b"$'\n' ;; esac
  done
  umask 077
  cat > "$STATE/env" <<EOF
NODE0_HOST=ushift-node01
NODE1_HOST=ushift-node02
VIP_ADDRESS=$VIP
VIP_INTERFACE=$vipnic
STORAGE_APPS_DISK=/dev/vdb
APP_DEPLOY_METHOD=direct
BUGGY_APP_ENABLED=true
RAW_EVIDENCE_DIR=$STATE/raw
${extra}
EOF
}

# The lab has one set of nodes. A CI job on this host's runner (Runner.Worker)
# and a local deploy or test must not overlap: each undoes the other's state
# (FAILURES.md #37). LAB_FORCE=1 skips the check.
no_ci_job() {
  [[ ${LAB_FORCE:-0} == 1 ]] && return 0
  if pgrep -f 'Runner\.Worker' >/dev/null; then
    die "a GitHub Actions job is running on this host's runner; wait for it (or cancel the run) and retry"
  fi
}

load_env() {
  [[ -f $STATE/env ]] || die "no $STATE/env: run lab/kvm/lab.sh up first"
  lab_path
  set -a
  # shellcheck disable=SC1091
  source "$STATE/env"
  if [[ -z ${PULL_SECRET:-} && -f $REPO/.env ]]; then
    # Only the pull secret: the rest of .env describes the CI lab.
    eval "$(grep -E '^PULL_SECRET=' "$REPO/.env" || true)"
  fi
  set +a
  [[ -n ${PULL_SECRET:-} ]] || die "PULL_SECRET not set (environment or repo .env)"
}

cmd_deploy() {
  load_env
  no_ci_job
  cd "$REPO/ansible"
  ansible-playbook storage.yml
  ansible-playbook site.yml
}

cmd_test() {
  load_env
  no_ci_job
  cd "$REPO"
  local args=("$@"); [[ ${#args[@]} -gt 0 ]] || args=(--extras)
  mkdir -p results/kvm
  local rc=0
  # A run from a modified tree is marked in its ref: the sha alone would claim
  # code that wasn't what ran.
  local ref; ref=$(git rev-parse --abbrev-ref HEAD)
  git diff --quiet HEAD -- ansible apps tools || ref+="+dirty"
  GITHUB_SHA=$(git rev-parse HEAD) GITHUB_REF_NAME=$ref GITHUB_EVENT_NAME=kvm-lab \
    python tools/run_tests.py --results-dir results/kvm "${args[@]}" || rc=$?
  python tools/publish.py results/kvm/results.json site-kvm
  log "published to site-kvm/ (lab/kvm/lab.sh dashboard)"
  return $rc
}

cmd_dashboard() {
  [[ -f $REPO/site-kvm/index.html ]] || die "no site-kvm/ yet: run lab/kvm/lab.sh test"
  log "dashboard on http://127.0.0.1:$DASHBOARD_PORT/ (Ctrl-C to stop)"
  exec python3 -m http.server --bind 127.0.0.1 --directory "$REPO/site-kvm" "$DASHBOARD_PORT"
}

cmd_offline() {
  cd "$REPO"
  python tools/offline_dashboard.py --site site-kvm -o dashboard-offline-kvm.html "$@"
}

cmd_rings() {
  load_env
  "$REPO/tools/rings.sh" "$@"
}

cmd_watch() {
  load_env
  python3 "$REPO/tools/edgewatch.py"
}

# Cockpit with PCP metrics (live and history) on both nodes. Local lab only:
# not part of site.yml, so CI measurements don't carry its overhead. RHEL
# refuses root logins in Cockpit, so a 'demo' admin user gets a generated
# password, kept in $STATE/cockpit.pass.
cmd_cockpit() {
  load_env
  [[ -f $STATE/cockpit.pass ]] || (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(12))' > "$STATE/cockpit.pass")
  local pw; pw=$(cat "$STATE/cockpit.pass")
  for n in "${NODES[@]}"; do
    log "Cockpit + PCP on ushift-$n"
    ssh "ushift-$n" "dnf -q -y install cockpit cockpit-pcp pcp-zeroconf >/dev/null && \
      systemctl enable --now cockpit.socket pmcd pmlogger >/dev/null 2>&1 && \
      { id demo >/dev/null 2>&1 || useradd -m -G wheel demo; } && chpasswd <<< 'demo:$pw'" \
      || die "Cockpit setup failed on ushift-$n"
  done
  log "Cockpit: https://${IP[node01]}:9090 and https://${IP[node02]}:9090  user demo, password in $STATE/cockpit.pass"
}

# Make this workstation the CI lab (OPERATIONS.md §4): a self-hosted GitHub
# runner with label ushift-lab as a systemd *user* service (linger: starts at
# boot, no sudo), the lab ssh wrappers on its PATH, and VM autostart. Only
# main reaches it; pull requests run lint on GitHub-hosted runners.
RUNNER_REPO=${RUNNER_REPO:-arthur-r-oliveira/1n1-microshift-ci}
RUNNER_DIR=${RUNNER_DIR:-$HOME/.local/share/ushift-lab-runner}
cmd_runner() {
  need_libvirt
  command -v gh >/dev/null || die "gh CLI needed (logged in as a repo admin)"
  lab_path
  if [[ ! -x $RUNNER_DIR/run.sh ]]; then
    local v; v=$(gh api repos/actions/runner/releases/latest --jq .tag_name | sed 's/^v//')
    mkdir -p "$RUNNER_DIR"
    log "downloading actions runner $v"
    curl -fsSL "https://github.com/actions/runner/releases/download/v$v/actions-runner-linux-x64-$v.tar.gz" | tar -C "$RUNNER_DIR" -xz
  fi
  if [[ ! -f $RUNNER_DIR/.runner ]]; then
    local token; token=$(gh api -X POST "repos/$RUNNER_REPO/actions/runners/registration-token" --jq .token)
    (cd "$RUNNER_DIR" && ./config.sh --unattended --url "https://github.com/$RUNNER_REPO" --token "$token" \
       --name kvm-ushift-lab --labels ushift-lab --work _work --replace >/dev/null)
  fi
  # The workflow's ssh/ansible must reach the nodes through the lab aliases.
  echo "$STATE/bin:/usr/local/bin:/usr/bin:/bin" > "$RUNNER_DIR/.path"
  mkdir -p "$HOME/.config/systemd/user"
  cat > "$HOME/.config/systemd/user/ushift-lab-runner.service" <<EOF
[Unit]
Description=GitHub Actions runner for the 1+1 MicroShift KVM lab
After=network-online.target

[Service]
WorkingDirectory=$RUNNER_DIR
# run.sh inherits this PATH (it ignores .path): the lab ssh wrappers come first.
Environment=PATH=$STATE/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$RUNNER_DIR/run.sh
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable --now ushift-lab-runner.service
  loginctl enable-linger "$USER" || log "could not enable linger: run 'sudo loginctl enable-linger $USER' so the runner starts at boot"
  for n in "${NODES[@]}"; do virsh autostart "ushift-$n" >/dev/null; done
  log "runner: $(systemctl --user is-active ushift-lab-runner.service); VMs autostart; linger=$(loginctl show-user "$USER" -p Linger --value)"
}

cmd_down() {
  no_ci_job
  need_libvirt
  local vms=("${NODES[@]}" "${CLIENTS[@]}")
  [[ ${1:-} == --all ]] && vms+=(bastion)
  for n in "${vms[@]}"; do
    virsh destroy "ushift-$n" >/dev/null 2>&1 || true
    virsh undefine "ushift-$n" --nvram --remove-all-storage >/dev/null 2>&1 || true
    rm -rf "$STATE/seed-$n"
  done
  if [[ ${1:-} == --all ]]; then
    local x
    for x in "" "${EXTRA_NETS[@]/#/-}"; do
      virsh net-destroy "$NET$x" >/dev/null 2>&1 || true
      virsh net-undefine "$NET$x" >/dev/null 2>&1 || true
    done
  fi
  rm -f "$STATE/env" "$STATE/known_hosts"
  log "down (the base image stays in pool $POOL; virsh vol-delete --pool $POOL rhel-9.8-base.qcow2 removes it)"
}

case ${1:-} in
  up|nets|clients|bastion|deploy|test|dashboard|offline|rings|watch|cockpit|runner|down) c=$1; shift; "cmd_$c" "$@" ;;
  *) sed -n '2,29p' "$0"; exit 2 ;;
esac
