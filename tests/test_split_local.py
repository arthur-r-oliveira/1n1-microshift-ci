"""Split brain with two real instances on localhost, in both modes.

node01 is active; the link between the instances is cut, node02 is promoted
too (both active, as with VRRP on a partitioned network) and each side takes
writes from its own client; then the link returns and node02 steps down.
islands: both sides end up with every acknowledged write.
single-writer: both sides converge on node01's history; node02's island
writes are discarded and reported.
"""
import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import uuid

import pytest

from conftest import REPO

import opcua_client
import store_client

PY = sys.executable


def free_ports(n):
    socks = [socket.socket() for _ in range(n)]
    for s in socks:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in socks]
    for s in socks:
        s.close()
    return ports


def wait_port(port, timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError(port)


def put_role(port, vrrp):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/role?source=notify", data=vrrp.encode(), method="PUT")
    urllib.request.urlopen(req, timeout=2).read()


def get(port, path):
    return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2).read())


def wait_for(cond, what, timeout=20):
    """Poll until cond() is true; fixed sleeps made these tests flaky on slow runners."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if cond():
                return
        except OSError:  # server busy or restarting: poll again
            pass
        time.sleep(0.1)
    pytest.fail(f"timed out after {timeout}s waiting for {what}")


class Lab:
    def __init__(self, tmp_path):
        self.tmp, self.procs = tmp_path, []
        self.cut = tmp_path / "cut"

    def start(self, args, env=None, log="x.log"):
        e = dict(os.environ, **(env or {}))
        self.procs.append(subprocess.Popen([PY, *args], env=e, stdout=open(self.tmp / log, "w"),
                                           stderr=subprocess.STDOUT))

    def split(self):
        self.cut.touch()
        time.sleep(0.3)

    def heal(self):
        self.cut.unlink()

    def stop(self):
        for p in self.procs:
            p.kill()
            p.wait()


@pytest.fixture
def lab(tmp_path):
    lab = Lab(tmp_path)
    yield lab
    lab.stop()


SPLIT_CASES = [
    ("islands", 8, 8),
    ("single-writer", 8, 8),
    ("single-writer", 60, 60),  # divergence deeper than any fixed overlap
    ("single-writer", 0, 12),   # only the standby wrote: its whole tail must go
]


@pytest.mark.parametrize("mode,a_writes,b_writes", SPLIT_CASES)
def test_store_split_brain(lab, mode, a_writes, b_writes):
    a, b, pa, pb = free_ports(4)
    lab.start([str(REPO / "tests/split_proxy.py"), str(lab.cut), f"{pa}:{a}", f"{pb}:{b}"], log="proxy.log")
    for node, port, peer in (("node01", a, pb), ("node02", b, pa)):
        lab.start([str(REPO / "apps/replicated-store/src/server.py")], log=f"{node}.log", env={
            "REPLICATION_MODE": mode, "NODE_NAME": node, "PORT": str(port), "DATA_DIR": str(lab.tmp / node),
            "PEER_URL": f"http://127.0.0.1:{peer}"})
    for p in (a, b, pa, pb):
        wait_port(p)
    put_role(a, "MASTER")
    put_role(b, "BACKUP")
    wait_for(lambda: get(a, "/stats")["role"] == "ACTIVE" and not get(a, "/stats")["catching_up"]
             and get(b, "/stats")["role"] == "STANDBY", "node01 ACTIVE, node02 STANDBY")
    acked = {"node01": set(), "node02": set()}

    def write(port, node):
        rid = str(uuid.uuid4())
        code, _ = store_client.call("POST", f"http://127.0.0.1:{port}/records", {"id": rid, "value": 1}, 2)
        assert code == 200
        acked[node].add(rid)

    for _ in range(10):
        write(a, "node01")
    lab.split()
    put_role(b, "MASTER")
    # Promotion first tries to catch up from the (unreachable) peer.
    wait_for(lambda: get(b, "/stats")["role"] == "ACTIVE" and not get(b, "/stats")["catching_up"],
             "node02 serving during the split")
    for i in range(max(a_writes, b_writes)):
        if i < a_writes:
            write(a, "node01")
        if i < b_writes:
            write(b, "node02")
    lab.heal()
    put_role(b, "BACKUP")
    wait_for(lambda: get(a, "/stats")["ids_sha256"] == get(b, "/stats")["ids_sha256"], "store logs to converge")
    v = store_client.verify(acked["node01"] | acked["node02"], {"node01": f"127.0.0.1:{a}", "node02": f"127.0.0.1:{b}"})
    assert v["identical"] and v["duplicates"] == 0
    st = get(a, "/stats")  # application metrics are reported
    assert st["writes"] >= a_writes + 10 and st["repl_calls"] > 0 and st["repl_rtt_ms"] is not None
    if mode == "islands":
        assert v["lost_acked"] == 0
    else:
        # node01 kept the VIP, so its history wins and none of its writes is
        # lost. node02's island writes are lost where they conflict; ones that
        # reached node01 while both were still ACTIVE, without a conflict, may
        # survive. Either way every loss is reported, once, by node02.
        hosts = {"node01": f"127.0.0.1:{a}", "node02": f"127.0.0.1:{b}"}
        assert store_client.verify(acked["node01"], hosts)["lost_acked"] == 0
        lost_b = store_client.verify(acked["node02"], hosts)["lost_acked"]
        if a_writes:
            assert lost_b == b_writes  # every node02 write conflicts with node01's
        assert get(a, "/stats")["discarded"] == 0
        assert get(b, "/stats")["discarded"] == lost_b


async def _write(port, values):
    c, ns = await opcua_client._session(f"127.0.0.1:{port}")
    try:
        for v in values:
            await opcua_client._call(c, ns, "WriteSetpoint", opcua_client.ua.Variant(
                float(v), opcua_client.ua.VariantType.Double))
    finally:
        await c.disconnect()


PLC_CASES = [
    ("islands", 4, 4),
    ("single-writer", 4, 4),
    ("single-writer", 55, 55),  # deeper than the 50-entry overlap
    ("single-writer", 0, 6),    # only the standby wrote
]


@pytest.mark.parametrize("mode,a_writes,b_writes", PLC_CASES)
def test_plc_split_brain(lab, mode, a_writes, b_writes):
    a, b, ra, rb, pa, pb = free_ports(6)
    lab.start([str(REPO / "tests/split_proxy.py"), str(lab.cut), f"{pa}:{a}", f"{pb}:{b}"], log="proxy.log")
    for node, port, role, peer in (("node01", a, ra, pb), ("node02", b, rb, pa)):
        lab.start([str(REPO / "apps/opcua-plc/src/plc.py")], log=f"{node}.log", env={
            "REPLICATION_MODE": mode, "NODE_NAME": node, "OPCUA_PORT": str(port), "ROLE_PORT": str(role),
            "DATA_DIR": str(lab.tmp / node), "PEER_OPCUA": f"opc.tcp://127.0.0.1:{peer}/",
            "OPCUA_ENDPOINT": f"opc.tcp://127.0.0.2:{port}/", "ROLE_LEASE_S": "0"})
    for p in (a, b, ra, rb, pa, pb):
        wait_port(p)
    put_role(ra, "MASTER")
    put_role(rb, "BACKUP")
    wait_for(lambda: get(ra, "/status")["role"] == "ACTIVE" and get(rb, "/status")["role"] == "STANDBY",
             "node01 ACTIVE, node02 STANDBY")
    acked = {a: set(), b: set()}

    def write(port, values):
        asyncio.run(_write(port, values))
        acked[port].update(f"{float(v):.3f}" for v in values)

    write(a, [100 + i for i in range(3)])
    lab.split()
    put_role(rb, "MASTER")
    # Single-writer promotion first tries to catch up from the (unreachable) peer:
    # CATCHING_UP until it gives up. Islands promotes at once.
    wait_for(lambda: get(rb, "/status")["role"] == "ACTIVE", "node02 serving during the split")
    write(a, [1000 + i for i in range(a_writes)])
    time.sleep(0.05)
    write(b, [2000 + i for i in range(b_writes)])  # written last: wins the LWW setpoint
    if mode == "islands":
        # node02 counts on its 100 ms process tick while ACTIVE; on a loaded
        # runner the heal could otherwise come before its first increment.
        wait_for(lambda: get(rb, "/status")["counts"].get("node02", 0) > 0, "node02 counting during the split")
    s1, s2 = get(ra, "/status"), get(rb, "/status")
    assert s1["role"] == s2["role"] == "ACTIVE"  # both islands serve during the split
    lab.heal()
    put_role(rb, "BACKUP")

    def converged():
        s1, s2 = get(ra, "/status"), get(rb, "/status")
        return s1["last_seq"] == s2["last_seq"] and s1["setpoint"] == s2["setpoint"] and s1.get("vv") == s2.get("vv")

    wait_for(converged, "PLC journals to converge")
    time.sleep(0.5)
    hosts = {"node01": f"127.0.0.1:{a}", "node02": f"127.0.0.1:{b}"}
    v = opcua_client.verify_writes(acked[a] | acked[b], hosts)
    s1, s2 = get(ra, "/status"), get(rb, "/status")
    assert v["identical"]
    assert s1["setpoint"] == s2["setpoint"]
    assert s1["writes"] >= 3 + a_writes and s1["repl_calls"] > 0 and s1["repl_rtt_ms"] is not None
    if mode == "islands":
        assert v["writes_lost"] == 0
        assert s1["setpoint_conflicts"] >= 1 and s2["setpoint_conflicts"] >= 1
        assert s1["setpoint"] == 2000.0 + b_writes - 1  # last write wins (node02 wrote last)
        assert s1["counts"]["node02"] > 0  # node02's island production is counted
    else:
        # As for the store: node01's writes all survive; node02's are lost where
        # they conflict, and every loss is reported once, by node02.
        assert opcua_client.verify_writes(acked[a], hosts)["writes_lost"] == 0
        lost_b = opcua_client.verify_writes(acked[b], hosts)["writes_lost"]
        if a_writes:
            assert lost_b == b_writes
        assert s1["discarded"] == 0 and s2["discarded"] == lost_b
