#!/usr/bin/env bash
# Dump the layered-defense configuration (user-docs/HLD.md §4.7) of both
# nodes, ring by ring, as raw CLI output. Read-only: nothing is changed.
#
#   lab/kvm/lab.sh rings                       # local KVM lab
#   NODE0_HOST=... NODE1_HOST=... tools/rings.sh [ring ...]   # any lab, root SSH
#   tools/rings.sh 1 3 | tee rings.txt         # only rings 1 and 3
#
# The output holds host names and paths; it is for operators, not for
# publishing (run_tests.py/publish.py are the redacted path).
set -euo pipefail
: "${NODE0_HOST:?set NODE0_HOST}" "${NODE1_HOST:?set NODE1_HOST}"
RINGS=${*:-1 2 3}

node_script() {
  cat <<'EOF'
set +e
export KUBECONFIG=/var/lib/microshift/resources/kubeadmin/kubeconfig
NODE=$(oc get nodes -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)
h()   { printf '\n--- %s\n' "$*"; }
run() { printf '$ %s\n' "$*"; eval "$@" 2>&1; }
configz() { oc get --raw "/api/v1/nodes/$NODE/proxy/configz" 2>/dev/null | python3 -c "
import json,sys; k=json.load(sys.stdin)['kubeletconfig']
for key in sys.argv[1:]: print(f'{key}: {json.dumps(k.get(key))}')" "$@"; }

ring1() {
  echo; echo "=========== RING 1: CPU partitioning (platform on reserved CPUs) ==========="
  h "CPUs on the node"; run "nproc; lscpu | grep -E '^(CPU\(s\)|On-line|NUMA node0)'"
  h "systemd CPUAffinity of platform services (drop-ins)"
  run "systemctl show -p Id -p CPUAffinity microshift crio ovs-vswitchd ovsdb-server keepalived | paste - - -"
  h "Effective affinity of the running processes"
  for u in microshift crio ovs-vswitchd keepalived; do
    pid=$(systemctl show -p MainPID --value $u); [ "$pid" != 0 ] && run "taskset -cp $pid  # $u"
  done
  h "No sandboxing on microshift.service (by design: an OOM there would kill etcd)"
  run "systemctl show microshift -p MemoryMax -p MemoryHigh -p ProtectSystem -p ProtectHome -p PrivateTmp"
  h "Drop-in files"; run "ls /etc/systemd/system/*.service.d/10-cpuaffinity.conf"
  h "Workload pinning (management pods)"; run "cat /etc/kubernetes/openshift-workload-pinning; echo"
  h "CRI-O workload partition"; run "cat /etc/crio/crio.conf.d/20-microshift-workload-partition.conf"
  h "Kubelet CPU manager (live config and state)"
  configz reservedSystemCPUs cpuManagerPolicy cpuManagerReconcilePeriod
  run "cat /var/lib/kubelet/cpu_manager_state; echo"
}

ring2() {
  echo; echo "=========== RING 2: storage isolation and eviction tripwires ==========="
  h "Volume groups and thin pools"; run "vgs"; run "lvs -o lv_name,vg_name,pool_lv,lv_size,data_percent,metadata_percent"
  h "LVMS device class"; run "cat /etc/microshift/lvmd.yaml"
  h "StorageClasses and PVCs"; run "oc get sc"; run "oc get pvc -A"
  h "Root filesystem (OS, etcd, images, ephemeral storage, logs)"; run "df -h / /var | sort -u"
  run "du -sh /var/lib/microshift /var/lib/containers /var/log/pods 2>/dev/null"
  h "Kubelet reservations and hard eviction (live config)"
  configz systemReserved evictionHard evictionPressureTransitionPeriod containerLogMaxSize containerLogMaxFiles
  h "Node capacity vs allocatable"
  run "oc get node $NODE -o jsonpath='{range .status.capacity}{end}capacity:    {.status.capacity}{\"\n\"}allocatable: {.status.allocatable}{\"\n\"}'"
  h "Node pressure conditions"
  run "oc get node $NODE -o jsonpath='{range .status.conditions[*]}{.type}={.status}  {end}{\"\n\"}'"
}

ring3() {
  echo; echo "=========== RING 3: namespace fence (dotnet-buggy-app) ==========="
  if ! oc get ns dotnet-buggy-app >/dev/null 2>&1; then echo "namespace dotnet-buggy-app not deployed (BUGGY_APP_ENABLED=false)"; return; fi
  h "LimitRange and ResourceQuota (used / hard)"; run "oc -n dotnet-buggy-app describe limitrange,resourcequota"
  h "NetworkPolicy"; run "oc -n dotnet-buggy-app get networkpolicy fence -o jsonpath='{.spec}'; echo"
  h "Pod resources, QoS and last termination"
  run "oc -n dotnet-buggy-app get pods -o custom-columns='POD:.metadata.name,PHASE:.status.phase,QOS:.status.qosClass,RESTARTS:.status.containerStatuses[0].restartCount,LAST:.status.containerStatuses[0].lastState.terminated.reason,EXIT:.status.containerStatuses[0].lastState.terminated.exitCode'"
  run "oc -n dotnet-buggy-app get deploy dotnet-buggy-app -o jsonpath='{.spec.template.spec.containers[0].resources}{\"\n\"}{.spec.template.spec.containers[0].env}{\"\n\"}'"
  h "Neighbours (restart counts)"; run "oc -n opcua-plc get pods"; run "oc -n replicated-store get pods"
}
EOF
}

for host in "$NODE0_HOST" "$NODE1_HOST"; do
  echo "################################################################################"
  echo "# $host   $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "################################################################################"
  calls=""; for r in $RINGS; do calls+="ring$r; "; done
  { node_script; echo "$calls"; } | ssh "$host" bash -s
  echo
done
