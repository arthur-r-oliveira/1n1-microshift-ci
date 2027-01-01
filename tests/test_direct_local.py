"""Client-side failover (T26) with two real PLCs and two island clients on localhost.

Each island client (tools/opcua_client.py DualWatcher) knows both servers:
its own island's node directly, the other node through a cross link. The
peer link and both cross links go through blackhole proxies (a silent cut:
nothing is closed, bytes just stop), and node loss is SIGSTOP on the PLC
process (frozen like a suspended VM). keepalived is simulated: node01 MASTER,
node02 BACKUP, no lease, and nothing changes the roles during these tests,
which is the point: the clients switch without it.
"""
import asyncio
import signal
import time

import pytest

from asyncua import ua

import opcua_client
from conftest import REPO
from test_split_local import free_ports, get, lab, put_role, wait_for, wait_port  # noqa: F401 (lab: fixture)

# T26a gates at 1.0 s on the lab; locally ~0.4 s measured. Headroom for the slower
# GitHub-hosted lint runners: this test checks the logic, the lab checks the time.
WRITE_GAP_LIMIT_S = 1.5


class Islands:
    """node01 + client A on island A, node02 + client B on island B."""

    def __init__(self, lab, mode):
        self.lab, self.mode = lab, mode
        a, b, ra, rb, pa, pb, xa, xb = free_ports(8)
        self.port = {"node01": a, "node02": b}
        self.role = {"node01": ra, "node02": rb}
        self.cut = {k: lab.tmp / f"cut-{k}" for k in ("peer", "cross_a", "cross_b")}
        lab.start([str(REPO / "tests/split_proxy.py"), "--blackhole", str(self.cut["peer"]),
                   f"{pa}:{a}", f"{pb}:{b}"], log="proxy-peer.log")
        lab.start([str(REPO / "tests/split_proxy.py"), "--blackhole", str(self.cut["cross_a"]), f"{xa}:{b}"],
                  log="proxy-cross-a.log")
        lab.start([str(REPO / "tests/split_proxy.py"), "--blackhole", str(self.cut["cross_b"]), f"{xb}:{a}"],
                  log="proxy-cross-b.log")
        self.proc = {}
        for node, port, role, peer in (("node01", a, ra, pb), ("node02", b, rb, pa)):
            lab.start([str(REPO / "apps/opcua-plc/src/plc.py")], log=f"{node}.log", env={
                "REPLICATION_MODE": mode, "NODE_NAME": node, "OPCUA_PORT": str(port), "ROLE_PORT": str(role),
                "DATA_DIR": str(lab.tmp / node), "PEER_OPCUA": f"opc.tcp://127.0.0.1:{peer}/",
                "ROLE_LEASE_S": "0"})
            self.proc[node] = lab.procs[-1]
        for p in (a, b, ra, rb, pa, pb, xa, xb):
            wait_port(p)
        put_role(ra, "MASTER")
        put_role(rb, "BACKUP")
        wait_for(lambda: get(ra, "/status")["role"] == "ACTIVE" and get(rb, "/status")["role"] == "STANDBY",
                 "node01 ACTIVE, node02 STANDBY")
        # Client A: node01 on its island, node02 over the cross link; B the other way round.
        self.ep = {"A": {"node01": f"127.0.0.1:{a}", "node02": f"127.0.0.1:{xa}"},
                   "B": {"node01": f"127.0.0.1:{xb}", "node02": f"127.0.0.1:{b}"}}
        self.clients = {}

    def start_clients(self):
        self.clients = {
            "A": opcua_client.DualWatcher(self.ep["A"], "node01", first_value=3_000_000.0).start(),
            "B": opcua_client.DualWatcher(self.ep["B"], "node02", first_value=4_000_000.0).start()}
        for c in self.clients.values():
            assert c.wait_ready(), "client sessions on both servers"
        return self.clients

    def status(self, node):
        return get(self.role[node], "/status")

    def acked_on(self, client, node, since):
        return any(a[1] == node and a[0] >= since for a in self.clients[client].data()["acked"].values())

    def settled(self):
        """Both clients writing to the MASTER (node01) and the journals in step;
        returns each node's setpoint-conflict count at that point. Right after
        start_clients a client may have written to its own island's node before
        its cross-link session was up: writes concurrent with the other
        island's, which count as conflicts once merged (FAILURES.md #40)."""
        t = time.time()
        wait_for(lambda: all(self.acked_on(c, "node01", t) for c in self.clients), "both clients on node01")
        self.converge()
        for c in self.clients.values():
            c.resume_writes()
        return {n: self.status(n)["setpoint_conflicts"] for n in self.port}

    def converge(self):
        for c in self.clients.values():
            c.pause_writes()
        wait_for(lambda: self.status("node01")["vv"] == self.status("node02")["vv"]
                 and self.status("node01")["setpoint"] == self.status("node02")["setpoint"], "journals to converge")

    def verify(self, client):
        hosts = {n: f"127.0.0.1:{p}" for n, p in self.port.items()}
        return opcua_client.verify_writes(self.clients[client].acked_ids(), hosts)

    def stop_clients(self):
        for c in self.clients.values():
            c.stop()


@pytest.fixture
def islands(lab):
    made = []

    def make(mode="islands"):
        made.append(Islands(lab, mode))
        return made[-1]
    yield make
    for i in made:
        for p in i.proc.values():
            p.send_signal(signal.SIGCONT)  # a frozen process can't be killed cleanly otherwise
        i.stop_clients()


async def _read(port, *ids):
    c, _ = await opcua_client._session(f"127.0.0.1:{port}")
    try:
        return [await c.get_node(i).read_value() for i in ids]
    finally:
        await c.disconnect()


async def _redundancy(port):
    c, _ = await opcua_client._session(f"127.0.0.1:{port}")
    try:
        red = c.get_node(ua.ObjectIds.Server_ServerRedundancy)
        uris = await (await red.get_child("0:ServerUriArray")).read_value()
        support = await c.get_node(ua.ObjectIds.Server_ServerRedundancy_RedundancySupport).read_value()
        level = await c.get_node(ua.ObjectIds.Server_ServiceLevel).read_value()
        return uris, support, level
    finally:
        await c.disconnect()


@pytest.mark.parametrize("mode,standby_level", [("islands", 200), ("single-writer", 100)])
def test_redundancy_nodes(islands, mode, standby_level):
    i = islands(mode)
    for node, level in (("node01", 255), ("node02", standby_level)):
        wait_for(lambda: asyncio.run(_redundancy(i.port[node]))[2] == level, f"{node} ServiceLevel {level}")
        uris, support, _ = asyncio.run(_redundancy(i.port[node]))
        assert uris == ["urn:1n1:plc:node01", "urn:1n1:plc:node02"]
        assert support == ua.RedundancySupport.Hot


def test_standby_takes_writes_only_in_islands(islands):
    for mode, takes in (("islands", True), ("single-writer", False)):
        i = islands(mode)
        wait_for(lambda: i.status("node02")["role"] == "STANDBY" and i.status("node02")["sl"] >= 100,
                 "node02 standby and caught up")
        try:
            asyncio.run(_write_one(i.port["node02"], 42.0))
            ok = True
        except Exception:
            ok = False
        assert ok is takes, mode


async def _write_one(port, value):
    c, ns = await opcua_client._session(f"127.0.0.1:{port}")
    try:
        return await opcua_client._call(c, ns, "WriteSetpoint", ua.Variant(value, ua.VariantType.Double))
    finally:
        await c.disconnect()


def test_node_loss_client_switches_and_loses_nothing(islands):
    """T26a/b: node01 frozen; client A writes on node02 within the gap limit,
    also across node02's promotion by keepalived (no catch-up stop in islands),
    goes home when node01 is back, and no acked write is lost after the merge."""
    i = islands()
    a = i.start_clients()["A"]
    wait_for(lambda: i.acked_on("A", "node01", 0), "client A writing to its own node")
    t_loss = time.time()
    i.proc["node01"].send_signal(signal.SIGSTOP)
    wait_for(lambda: i.acked_on("A", "node02", t_loss), "client A writing to node02", timeout=10)
    t_promote = time.time()
    put_role(i.role["node02"], "MASTER")  # keepalived after the master-down interval
    s2 = i.status("node02")
    assert (s2["role"], s2["sl"]) == ("ACTIVE", 255), s2  # promoted at once, never CATCHING_UP
    t_back = time.time() + 1.5
    wait_for(lambda: time.time() > t_back, "writes on node02 after its promotion")
    assert i.acked_on("A", "node02", t_promote + 1.0)
    put_role(i.role["node02"], "BACKUP")  # node01 back as MASTER
    i.proc["node01"].send_signal(signal.SIGCONT)
    wait_for(lambda: i.acked_on("A", "node01", t_back), "client A back home on node01", timeout=15)
    m = opcua_client.dual_metrics(a.data(), t_loss, t_back)
    assert m["write_gap_s"] <= WRITE_GAP_LIMIT_S, m
    assert m["acked_by"].get("node02", 0) > 0 and "node01->node02" in m["switches"], m
    mb = opcua_client.dual_metrics(i.clients["B"].data(), t_loss, t_back)
    assert mb["write_gap_s"] <= WRITE_GAP_LIMIT_S, mb  # node02 doesn't wait for its frozen peer
    i.converge()
    for c in ("A", "B"):
        v = i.verify(c)
        assert v["writes_lost"] == 0, (c, v)


def test_replication_cut_only_keeps_one_writer(islands):
    """T26c: the servers can't talk but both clients see both: both write to the
    MASTER (highest ServiceLevel), so the islands never diverge."""
    i = islands()
    i.start_clients()
    before = i.settled()
    i.cut["peer"].touch()
    t0 = time.time()
    wait_for(lambda: time.time() > t0 + 3, "writes during the replication cut")
    t1 = time.time()
    i.cut["peer"].unlink()
    for c in ("A", "B"):
        m = opcua_client.dual_metrics(i.clients[c].data(), t0, t1)
        assert set(m["acked_by"]) == {"node01"}, (c, m)
    i.converge()
    # No new conflict from the cut (the lab's T26c gates the same delta).
    assert {n: i.status(n)["setpoint_conflicts"] for n in i.port} == before
    for c in ("A", "B"):
        assert i.verify(c)["writes_lost"] == 0


def test_island_split_each_client_keeps_writing(islands):
    """T26d: peer and cross links cut: each client writes to its own island's
    node (node02 is still BACKUP: it takes writes because islands is
    active-active). On heal: per writer nothing lost, one merged history."""
    i = islands()
    i.start_clients()
    for k in ("peer", "cross_a", "cross_b"):
        i.cut[k].touch()
    t0 = time.time()
    wait_for(lambda: i.acked_on("B", "node02", t0 + 1.0), "client B writing on its island", timeout=10)
    t1 = time.time()
    for k in ("peer", "cross_a", "cross_b"):
        i.cut[k].unlink()
    mb = opcua_client.dual_metrics(i.clients["B"].data(), t0, t1)
    assert mb["write_gap_s"] <= WRITE_GAP_LIMIT_S, mb
    assert i.status("node02")["role"] == "STANDBY"  # keepalived never moved: no promotion needed
    i.converge()
    s1, s2 = i.status("node01"), i.status("node02")
    assert s1["setpoint"] == s2["setpoint"]
    assert s1["setpoint_conflicts"] >= 1
    for c in ("A", "B"):
        v = i.verify(c)
        assert v["writes_lost"] == 0 and v["identical"], (c, v)


def test_plc_in_step_covers_both_modes():
    """T26's convergence check on the lab (run_tests.plc_in_step): single-writer
    status has no version vector, and used to never count as converged."""
    import run_tests
    sw = {"mode": "single-writer", "setpoint": 5.0, "last_seq": 40}
    assert run_tests.plc_in_step(sw, dict(sw))
    assert not run_tests.plc_in_step(sw, {**sw, "last_seq": 39})
    assert not run_tests.plc_in_step(sw, {**sw, "setpoint": 6.0})
    isl = {"mode": "islands", "setpoint": 5.0, "vv": {"node01": 3, "node02": 2}, "last_seq": 5}
    assert run_tests.plc_in_step(isl, dict(isl))
    assert not run_tests.plc_in_step(isl, {**isl, "vv": {"node01": 3, "node02": 1}})
    assert not run_tests.plc_in_step(None, isl)
