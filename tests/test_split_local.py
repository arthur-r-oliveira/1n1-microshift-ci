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
    time.sleep(0.5)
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
    time.sleep(0.3)
    for i in range(max(a_writes, b_writes)):
        if i < a_writes:
            write(a, "node01")
        if i < b_writes:
            write(b, "node02")
    lab.heal()
    put_role(b, "BACKUP")
    time.sleep(4)
    v = store_client.verify(acked["node01"] | acked["node02"], {"node01": f"127.0.0.1:{a}", "node02": f"127.0.0.1:{b}"})
    assert v["identical"] and v["duplicates"] == 0
    st = get(a, "/stats")  # application metrics are reported
    assert st["writes"] >= a_writes + 10 and st["repl_calls"] > 0 and st["repl_rtt_ms"] is not None
    if mode == "islands":
        assert v["lost_acked"] == 0
    else:
        assert v["lost_acked"] == b_writes  # node02's island writes, all reported
        assert get(b, "/stats")["discarded"] == b_writes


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
    time.sleep(1.0)
    acked = set()

    def write(port, values):
        asyncio.run(_write(port, values))
        acked.update(f"{float(v):.3f}" for v in values)

    write(a, [100 + i for i in range(3)])
    lab.split()
    put_role(rb, "MASTER")
    time.sleep(1.0)
    write(a, [1000 + i for i in range(a_writes)])
    time.sleep(0.05)
    write(b, [2000 + i for i in range(b_writes)])  # written last: wins the LWW setpoint
    s1, s2 = get(ra, "/status"), get(rb, "/status")
    assert s1["role"] == s2["role"] == "ACTIVE"  # both islands serve during the split
    lab.heal()
    put_role(rb, "BACKUP")
    t0 = time.time()
    while time.time() - t0 < 10:
        s1, s2 = get(ra, "/status"), get(rb, "/status")
        if s1["last_seq"] == s2["last_seq"] and s1["setpoint"] == s2["setpoint"] and s1.get("vv") == s2.get("vv"):
            break
        time.sleep(0.2)
    time.sleep(0.5)
    v = opcua_client.verify_writes(acked, {"node01": f"127.0.0.1:{a}", "node02": f"127.0.0.1:{b}"})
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
        assert v["writes_lost"] == b_writes and s2["discarded"] == b_writes
