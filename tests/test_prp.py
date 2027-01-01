"""PRP (prp0, role prp) without a lab: the shadow VRRP instance is rendered on
prp0 only when PRP is on and leaves the VIP instances and replication as the
article has them; other tests never see its journal lines; T27's helpers and
the group selection behave. The lab side is T27 in tools/run_tests.py."""
from pathlib import Path

import jinja2
import yaml

import publish
import run_tests

REPO = Path(__file__).resolve().parent.parent
GROUP_VARS = yaml.safe_load((REPO / "ansible/group_vars/all.yml").read_text())
MGMT = {"node01": "198.51.100.11", "node02": "198.51.100.12"}


def render(path, prp, host="node01", lab_repl=()):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(REPO / "ansible/roles"),
                             undefined=jinja2.StrictUndefined, trim_blocks=True)
    env.filters["bool"] = lambda v: v if isinstance(v, bool) else str(v).lower() in ("true", "1", "yes")
    env.filters["difference"] = lambda a, b: [x for x in a if x not in b]
    vip = {"name": "VIP1", "address": "198.51.100.10", "interface": "eth1", "vrid": 51, "master": "node01",
           "table": 224, "app_notify": True}
    return env.get_template(path).render(
        groups={"microshift_nodes": ["node01", "node02"]}, inventory_hostname=host,
        ansible_default_ipv4={"address": MGMT[host], "network": "198.51.100.0", "prefix": "24",
                              "gateway": "198.51.100.1", "interface": "br-ex"},
        hostvars={h: {"ansible_default_ipv4": {"address": ip}} for h, ip in MGMT.items()},
        keepalived_active_vips=[vip], keepalived_vrrp_interface="br-ex", prp_interface="prp0", prp_vrid=60,
        keepalived_check_name="check", keepalived_check_interval=2, keepalived_unicast=True,
        keepalived_vip_policy_routing=False, keepalived_virtual_server=False, keepalived_real_server_port=80,
        prp_active=prp, prp_net="203.0.113", lab_net_octet=GROUP_VARS["lab_net_octet"],
        lab_repl=list(lab_repl), store_namespace="s", store_nodeport=30500, plc_namespace="p",
        plc_nodeport=30484, replication_mode="islands")


def instances(conf):
    return [blk.split("\n}\n", 1)[0] for blk in conf.split("vrrp_instance ")[1:]]


def test_no_shadow_instance_without_prp():
    conf = render("keepalived/templates/keepalived.conf.j2", prp=False)
    assert "VI_PRP" not in conf and "203.0.113" not in conf


def test_shadow_instance_on_prp0_leaves_the_vip_instance_alone():
    plain = render("keepalived/templates/keepalived.conf.j2", prp=False, host="node02")
    conf = render("keepalived/templates/keepalived.conf.j2", prp=True, host="node02")
    vip, shadow = instances(conf)
    assert vip == instances(plain)[0]  # VIP instance byte-identical with and without PRP
    assert vip.startswith("VI_VIP1") and "interface br-ex" in vip and "unicast_src_ip 198.51.100.12" in vip
    assert shadow.startswith("VI_PRP")
    for line in ("interface prp0", "virtual_router_id 60", "state BACKUP", "priority 99",
                 "unicast_src_ip 203.0.113.12", "203.0.113.10/32 dev prp0"):
        assert line in shadow
    assert shadow.split("unicast_peer {", 1)[1].split("}", 1)[0].split() == ["203.0.113.11"]
    assert "track_script" not in shadow
    # T03 reads the first state/priority in the file: still the VIP instance's.
    assert conf.index("priority 99") < conf.index("VI_PRP")


def test_replication_peer_ignores_prp():
    repl = [{"name": "repl", "prefix": "192.0.2"}]
    assert "http://192.0.2.12:30500" in render("app/templates/store-peer.yaml.j2", prp=True, lab_repl=repl)
    assert "http://198.51.100.12:30500" in render("app/templates/store-peer.yaml.j2", prp=True)


def test_prp_on_by_default_vrrp_on_management():
    assert "default('true', true)" in GROUP_VARS["prp_enabled"]
    assert GROUP_VARS["keepalived_vrrp_interface"] == "{{ ansible_default_ipv4.interface }}"
    assert GROUP_VARS["prp_interface"] == "prp0"


class _Ctx:
    node0, node1 = "n0", "n1"
    node_ip = {"n0": "198.51.100.11", "n1": "198.51.100.12"}

    def __init__(self, prp):
        self.net_ip = {"repl": {"n1": "192.0.2.12"}, "isla": {}, "islb": {},
                       "prp": {"n0": "203.0.113.11", "n1": "203.0.113.12"} if prp else {}}


def test_cuts_leave_prp0_alone():
    # prp0 carries only T27's traffic: T20/T21/T24 cuts don't touch it.
    assert run_tests.peer_ips(_Ctx(True), "n1") == ["198.51.100.12", "192.0.2.12"]
    assert run_tests.prp_on(_Ctx(True)) and not run_tests.prp_on(_Ctx(False))


def test_journal_hides_the_shadow_instance(monkeypatch):
    text = ("100.0 h Keepalived_vrrp[1]: (VI_VIP1) Entering MASTER STATE\n"
            "100.5 h Keepalived_vrrp[1]: (VI_PRP) Entering MASTER STATE\n")
    monkeypatch.setattr(run_tests, "out", lambda h, cmd, timeout=120: text)
    assert [m for _, m in run_tests.journal("h", 99)] == ["h Keepalived_vrrp[1]: (VI_VIP1) Entering MASTER STATE"]
    both = run_tests.journal("h", 99, include_prp=True)
    assert len(both) == 2
    assert run_tests.prp_states({"node02": both}, 100.0, 101.0) == {"node02": ["MASTER"]}
    assert run_tests.prp_states({"node02": both}, 100.6, 101.0) == {"node02": []}


def test_ping_counts():
    assert run_tests.ping_counts("2400 packets transmitted, 2400 received, 0% packet loss") == (2400, 2400, 0)
    assert run_tests.ping_counts("2400 packets transmitted, 2390 received, +3 duplicates, 0% loss") == (2400, 2390, 3)
    assert run_tests.ping_counts("ping: connect: Network is unreachable") is None


def test_prp_group_runs_by_default_and_can_be_skipped():
    assert "prp" in run_tests.select_groups(None, "", False)
    assert "prp" not in run_tests.select_groups(None, "prp", False)
    assert run_tests.select_groups(None, " prp , edge", True) >= {"extras", "static"}
    assert "edge" not in run_tests.select_groups(None, "prp,edge", True)
    assert run_tests.select_groups("prp,static", "prp", False) == {"static"}


def test_summary_carries_the_prp_flag():
    r = {"run_id": "1", "started": "2026-12-30T00:00:00+00:00", "verdict": "pass", "tests": [],
         "prp_enabled": True,
         "prp": {"T27a": {"ping_lost": 0, "vrrp_changes": {"node01": [], "node02": []}},
                 "T27b": {"ping_lost": 2, "vrrp_changes": {"node01": [], "node02": ["MASTER"]}}}}
    s = publish.summary(r)
    assert s["prp_enabled"] is True
    assert s["prp"] == {"ping_lost_a": 0, "ping_lost_b": 2, "vrrp_changes_single_lan": 1}
    r.pop("prp")
    r["prp_enabled"] = False
    assert publish.summary(r)["prp"] == {}


def test_prp_outcome():
    assert run_tests.prp_outcome([], ["MASTER"]).startswith("split")
    seen = run_tests.prp_outcome(["FAULT", "BACKUP", "MASTER"], ["FAULT", "BACKUP"])  # KVM lab, 1 Jan 2027
    assert seen.startswith("FAULT on both")
    assert run_tests.prp_outcome([], []) == "no reaction"
