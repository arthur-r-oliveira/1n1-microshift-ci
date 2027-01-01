"""Layered defense (edge collapse) without a lab: the MicroShift config and
lvmd templates render to what the kubelet and TopoLVM expect, the buggy app's
manifests fit inside their own fence, and T25's pure helpers read pod and
probe data correctly. The lab side is T25 in tools/run_tests.py."""
import datetime
import re
from pathlib import Path

import jinja2
import pytest
import yaml

import probe
import run_tests

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "ansible/roles/microshift/templates"
APP = REPO / "apps/dotnet-buggy-app"
GROUP_VARS = yaml.safe_load((REPO / "ansible/group_vars/all.yml").read_text())


def render(name, **overrides):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATES), undefined=jinja2.StrictUndefined,
                             trim_blocks=True)  # Ansible's template module default
    env.filters["bool"] = lambda v: str(v).lower() in ("true", "1", "yes")
    vars_ = {k: v for k, v in GROUP_VARS.items() if not (isinstance(v, str) and "{{" in v)}
    vars_.update(microshift_storage_driver="lvms", microshift_workload_partitioning=True,
                 keepalived_vips=[{"address": "192.0.2.10"}, {"address": ""}],
                 ansible_default_ipv4={"address": "192.0.2.11"})
    vars_.update(overrides)
    return env.get_template(name).render(**vars_)


def quantity(q):
    """Kubernetes quantity -> float (cores or bytes)."""
    m = re.fullmatch(r"([0-9.]+)(m|Ki|Mi|Gi|Ti)?", str(q))
    assert m, q
    mult = {None: 1, "m": 1e-3, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}[m.group(2)]
    return float(m.group(1)) * mult


def manifest(name):
    return yaml.safe_load((APP / name).read_text())


# ------------------------------------------------- Ring 1/2: config.yaml

def test_config_partitioning_on():
    cfg = yaml.safe_load(render("config.yaml.j2"))
    k = cfg["kubelet"]
    assert k["reservedSystemCPUs"] == GROUP_VARS["microshift_reserved_cpus"]
    assert k["cpuManagerPolicy"] == "static"
    assert cfg["apiServer"]["subjectAltNames"] == ["192.0.2.10", "192.0.2.11"]  # VIP, node IP


def test_config_partitioning_off_keeps_ring2():
    k = yaml.safe_load(render("config.yaml.j2", microshift_workload_partitioning=False))["kubelet"]
    assert "reservedSystemCPUs" not in k and "cpuManagerPolicy" not in k
    assert "evictionHard" in k and "systemReserved" in k


def test_eviction_lists_every_signal():
    """evictionHard replaces the kubelet defaults as a whole: a missing signal
    silently disables it."""
    ev = yaml.safe_load(render("config.yaml.j2"))["kubelet"]["evictionHard"]
    assert set(ev) == {"memory.available", "nodefs.available", "nodefs.inodesFree", "imagefs.available"}
    assert quantity(ev["memory.available"]) >= 100 * 2**20  # never below the kubelet default
    assert int(ev["nodefs.available"].rstrip("%")) >= 10


def test_node_ip_is_an_api_san():
    # The controller's kubernetes.core tasks use the kubeconfig MicroShift
    # writes for this SAN (roles/k8s).
    assert "192.0.2.11" in yaml.safe_load(render("config.yaml.j2"))["apiServer"]["subjectAltNames"]


def test_log_rotation_bounded():
    k = yaml.safe_load(render("config.yaml.j2"))["kubelet"]
    assert quantity(k["containerLogMaxSize"]) * k["containerLogMaxFiles"] <= 256 * 2**20


def test_storage_none_still_renders():
    cfg = yaml.safe_load(render("config.yaml.j2", microshift_storage_driver="none"))
    assert cfg["storage"] == {"driver": "none"}


# ------------------------------------------------ Ring 1: no sandboxing

def test_cpuaffinity_dropin_only_pins():
    """CPUAffinity only: MemoryMax/sandboxing on microshift.service would let
    an OOM take etcd down with it."""
    text = render("cpuaffinity.conf.j2")
    keys = [ln.split("=", 1)[0] for ln in text.splitlines() if "=" in ln and not ln.startswith("#")]
    assert keys == ["CPUAffinity"]
    assert "CPUAffinity=0-1" in text


def test_crio_and_pinning_agree():
    cpus = GROUP_VARS["microshift_reserved_cpus"]
    assert f'"cpuset": "{cpus}"' in render("workload-pinning.j2")
    crio = render("crio-workload-partition.conf.j2")
    assert f'infra_ctr_cpuset = "{cpus}"' in crio
    assert 'activation_annotation = "target.workload.openshift.io/management"' in crio


# ------------------------------------------------------- Ring 2: lvmd

@pytest.mark.parametrize("layout,thin", [
    ({"vg": "apps", "thin": "thinpool"}, True),
    ({"vg": "rhel", "thin": "apps-thin"}, True),
    ({"vg": "rhel", "thin": ""}, False),
])
def test_lvmd_layouts(layout, thin):
    dc = yaml.safe_load(render("lvmd.yaml.j2", microshift_lvms_layout=layout))["device-classes"]
    assert len(dc) == 1 and dc[0]["name"] == "default" and dc[0]["default"] is True
    assert dc[0]["volume-group"] == layout["vg"]
    if thin:
        assert dc[0]["type"] == "thin"
        assert dc[0]["thin-pool"]["name"] == layout["thin"]
        assert dc[0]["thin-pool"]["overprovision-ratio"] >= 1.0
        assert "spare-gb" not in dc[0]
    else:
        assert "type" not in dc[0] and dc[0]["spare-gb"] == GROUP_VARS["microshift_lvms_spare_gb"]


# ----------------------------------------------- Ring 3: the fence

def test_kustomization_lists_every_manifest():
    k = manifest("kustomization.yaml")
    assert sorted(k["resources"]) == sorted(p.name for p in APP.glob("*.yaml") if p.name != "kustomization.yaml")
    assert k["namespace"] == GROUP_VARS["buggy_namespace"]


def test_containers_fit_limitrange_and_quota():
    dep = manifest("deployment.yaml")
    lr = {x["type"]: x for x in manifest("limitrange.yaml")["spec"]["limits"]}["Container"]
    hard = manifest("resourcequota.yaml")["spec"]["hard"]
    containers = dep["spec"]["template"]["spec"]["containers"]
    for c in containers:
        res = c["resources"]
        for r in ("cpu", "memory", "ephemeral-storage"):
            assert r in res["limits"] and r in res["requests"], (c["name"], r)
            assert quantity(res["limits"][r]) <= quantity(lr["max"][r])
            assert quantity(res["requests"][r]) <= quantity(res["limits"][r])
    for r in ("cpu", "memory", "ephemeral-storage"):
        total = sum(quantity(c["resources"]["limits"][r]) for c in containers)
        assert total <= quantity(hard[f"limits.{r}"]), r
    # Defaults (for containers that forget limits) fit as well.
    for r in ("cpu", "memory", "ephemeral-storage"):
        assert quantity(lr["default"][r]) <= quantity(lr["max"][r])


def test_quota_forbids_pvcs_and_load_balancers():
    hard = manifest("resourcequota.yaml")["spec"]["hard"]
    assert hard["persistentvolumeclaims"] == "0" and hard["requests.storage"] == "0"
    assert hard["services.loadbalancers"] == "0"


def test_deployment_hardening():
    dep = manifest("deployment.yaml")
    spec = dep["spec"]["template"]["spec"]
    assert dep["spec"]["strategy"]["type"] == "Recreate"  # a rolling update needs 2x quota
    assert spec["securityContext"]["runAsNonRoot"] is True
    assert spec["automountServiceAccountToken"] is False
    env = {e["name"]: e["value"] for e in spec["containers"][0]["env"]}
    # The GC limit must sit above the container limit, or the leak ends in
    # an in-process OutOfMemoryException instead of the kernel's OOM kill
    # (FAILURES.md #31).
    limit = quantity(spec["containers"][0]["resources"]["limits"]["memory"])
    assert int(env["DOTNET_GCHeapHardLimit"], 16) > limit
    assert "DOTNET_GCHeapHardLimitPercent" not in env
    assert env["DOTNET_DbgEnableMiniDump"] == "0"
    tmp = next(v for v in spec["volumes"] if v["name"] == "tmp")
    assert quantity(tmp["emptyDir"]["sizeLimit"]) < quantity(spec["containers"][0]["resources"]["limits"]["ephemeral-storage"])


def test_service_nodeport_matches_test():
    svc = manifest("service.yaml")
    assert svc["spec"]["ports"][0]["nodePort"] == run_tests.BUGGY_PORT == GROUP_VARS["buggy_nodeport"]
    assert run_tests.BUGGY_NS == GROUP_VARS["buggy_namespace"]


# ------------------------------------------------ T25 pure helpers

def pod(restarts=0, last=None, phase="Running", reason=None):
    cs = {"restartCount": restarts, "ready": phase == "Running"}
    if last:
        cs["lastState"] = {"terminated": {"reason": last}}
    st = {"phase": phase, "containerStatuses": [cs]}
    if reason:
        st["reason"] = reason
    return {"status": st}


def test_pod_readers():
    p = pod(2, "OOMKilled")
    assert run_tests.pod_restarts(p) == 2
    assert run_tests.last_termination_reason(p) == "OOMKilled"
    assert run_tests.last_termination_reason(pod()) is None
    assert run_tests.is_evicted(pod(phase="Failed", reason="Evicted"))
    assert not run_tests.is_evicted(pod(phase="Failed", reason="Error"))


def test_eviction_messages_from_events():
    """K8s 1.35: the evicted pod ends Succeeded; only the Event says Evicted."""
    ev = {"items": [
        {"reason": "Evicted", "involvedObject": {"kind": "Pod"}, "lastTimestamp": "2026-11-19T16:31:15Z",
         "message": 'Usage of EmptyDir volume "tmp" exceeds the limit "256Mi".'},
        {"reason": "Evicted", "involvedObject": {"kind": "Pod"}, "lastTimestamp": "2026-11-19T16:00:00Z",
         "message": "old"},
        {"reason": "Started", "involvedObject": {"kind": "Pod"}, "lastTimestamp": "2026-11-19T16:31:16Z"},
    ]}
    since = datetime.datetime(2026, 11, 19, 16, 31, 0, tzinfo=datetime.timezone.utc).timestamp()
    assert run_tests.eviction_messages(ev, since) == ['Usage of EmptyDir volume "tmp" exceeds the limit "256Mi".']
    assert run_tests.eviction_messages({"items": []}, since) == []


def S(t, ok):
    return probe.Sample(t, "api", ok, "n" if ok else None, 1.0)


def test_availability():
    assert run_tests.availability([S(0, True), S(1, True)]) == (1.0, 0.0)
    # outage from the first failure (t=1) to the next OK (t=3.5)
    assert run_tests.availability([S(0, True), S(1, False), S(2, False), S(3.5, True), S(4, True)]) == (0.6, 2.5)
    # never recovered: up to the last sample
    assert run_tests.availability([S(0, True), S(1, False), S(5, False)]) == (round(1 / 3, 4), 4.0)
    assert run_tests.availability([]) == (0.0, None)


def test_keepalived_states():
    lines = [(1.0, "node01 Keepalived_vrrp[1]: (VIP1) Entering BACKUP STATE"),
             (2.0, "node01 Keepalived_vrrp[1]: Script `check` now returning 0"),
             (3.0, "node02 Keepalived_vrrp[1]: (VIP1) Entering MASTER STATE")]
    assert run_tests.keepalived_states(lines) == [(1.0, "BACKUP"), (3.0, "MASTER")]


# ------------------------------------------------ probe: https-status

def test_status_ok():
    assert probe.status_ok(200, b"ok")
    assert probe.status_ok(200, b"ok\n")
    assert not probe.status_ok(500, b"ok")
    assert not probe.status_ok(200, b"[-]etcd failed")


def test_https_status_unreachable_is_a_failed_sample():
    s = probe.sample_once(probe.Target("api-x", "https-status", "127.0.0.1", 9, path="/readyz"), 0.5)
    assert not s.ok and s.node is None and s.error
