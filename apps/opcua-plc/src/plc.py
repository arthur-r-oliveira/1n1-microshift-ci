"""Simulated PLC with OPC-UA server-to-server redundancy (1+1 MicroShift).

One instance per node, behind the keepalived VIP. Both serve OPC-UA on 4840.
The ACTIVE instance runs the "process" (a production counter at 10 Hz plus a
simulated temperature) and accepts setpoint writes through the WriteSetpoint
method. All replication between the two instances happens over OPC-UA:

* data: the active instance calls Replicate(json) on its peer (a method on
  the peer's server) with its state (counter, setpoint, epoch) every 100 ms,
  and synchronously for every acknowledged setpoint write (journal entry);
* status: each server publishes its own role/ServiceLevel (255 active,
  100 standby, 1 catching up) and the peer's status learned over that link
  (Peer.Role, Peer.ServiceLevel, Peer.LastSync);
* catch-up: an instance that becomes ACTIVE first calls GetJournal(since) and
  reads the state from its peer, then serves.

State and the setpoint journal are persisted on the instance's PVC.
The role comes from keepalived (notify/sync hooks -> HTTP PUT /role on 8081).
"""
import asyncio
import json
import math
import os
import time

from asyncua import Client, Server, ua
from asyncua.common.methods import uamethod
from asyncua.ua.uaerrors import BadInvalidState

NODE = os.environ.get("NODE_NAME", "unknown")
PEER = os.environ.get("PEER_OPCUA", "")          # opc.tcp://<peer>:30484/
DATA = os.environ.get("DATA_DIR", "/data")
ROLE_PORT = int(os.environ.get("ROLE_PORT", "8081"))
NS = "urn:1n1:plc"
STATE_PATH = os.path.join(DATA, "state.json")
JOURNAL_PATH = os.path.join(DATA, "journal.jsonl")
SL = {"ACTIVE": 255, "STANDBY": 100, "CATCHING_UP": 1}

st = {"role": "STANDBY", "epoch": 0, "counter": 0, "setpoint": 0.0, "catching_up": False,
      "last_notify": 0.0, "peer_role": "UNKNOWN", "peer_sl": 0, "peer_last_sync": 0.0,
      "peer_acked_seq": 0, "conflicts": 0, "discarded": [], "last_catchup_s": None, "last_catchup_ok": None}
OVERLAP = 50  # recent entries re-sent on push/catch-up so a divergence behind the acked seq is found
journal = []          # journal[i]["seq"] == i + 1
journal_ids = set()
nodes = {}            # name -> asyncua Node
peer = {"client": None}


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {NODE} {msg}", flush=True)


# ------------------------------------------------------------- persistence

def load():
    os.makedirs(DATA, exist_ok=True)
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            s = json.load(f)
        st.update(counter=s.get("counter", 0), setpoint=s.get("setpoint", 0.0), epoch=s.get("epoch", 0))
    if os.path.exists(JOURNAL_PATH):
        with open(JOURNAL_PATH) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    break
                if e["seq"] != len(journal) + 1:
                    break
                journal.append(e)
                journal_ids.add(e["id"])


def save_state():
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"counter": st["counter"], "setpoint": st["setpoint"], "epoch": st["epoch"]}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_PATH)


def append_entry(e):
    with open(JOURNAL_PATH, "a") as f:
        f.write(json.dumps(e, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())
    journal.append(e)
    journal_ids.add(e["id"])


def truncate(seq):
    """Drop journal entries from `seq` on (diverged tail); keep them as discarded."""
    dropped = journal[seq - 1:]
    del journal[seq - 1:]
    tmp = JOURNAL_PATH + ".tmp"
    with open(tmp, "w") as f:
        for e in journal:
            f.write(json.dumps(e, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, JOURNAL_PATH)
    journal_ids.clear()
    journal_ids.update(e["id"] for e in journal)
    st["discarded"] += [{"id": e["id"], "seq": e["seq"], "epoch": e["epoch"], "origin": e["origin"]} for e in dropped]
    log(f"journal diverged at seq {seq}: discarded {len(dropped)} entries from epoch {dropped[0]['epoch']}")


def apply_entries(entries):
    """Apply replicated entries. On a divergence the entry from the higher epoch
    wins: the loser's tail is discarded (and reported), so journals converge."""
    for e in sorted(entries, key=lambda x: x["seq"]):
        if e["seq"] <= len(journal):
            mine = journal[e["seq"] - 1]
            if mine["id"] == e["id"]:
                continue
            st["conflicts"] += 1
            if e["epoch"] > mine["epoch"]:
                truncate(e["seq"])
            else:
                continue  # ours wins; the peer truncates when it gets our entries
        if e["seq"] != len(journal) + 1:
            return False  # gap; sender resends from our last seq
        if e["id"] in journal_ids:
            # Same value already accepted at another position (client retry
            # across the switch): keep one copy, the later epoch's position wins.
            old = next(j for j in journal if j["id"] == e["id"])
            if e["epoch"] > old["epoch"]:
                truncate(old["seq"])
                if e["seq"] != len(journal) + 1:
                    return False
            else:
                continue
        append_entry(e)
        st["setpoint"] = e["value"]
    return True


# ------------------------------------------------------------ OPC-UA nodes

async def publish():
    """Mirror the in-memory state into the address space."""
    role = "CATCHING_UP" if st["catching_up"] else st["role"]
    await nodes["Counter"].write_value(ua.Variant(st["counter"], ua.VariantType.Int64))
    await nodes["Setpoint"].write_value(ua.Variant(float(st["setpoint"]), ua.VariantType.Double))
    await nodes["Sequence"].write_value(ua.Variant(len(journal), ua.VariantType.Int64))
    await nodes["Role"].write_value(role)
    await nodes["Epoch"].write_value(ua.Variant(st["epoch"], ua.VariantType.Int64))
    await nodes["ServiceLevel"].write_value(ua.Variant(SL[role], ua.VariantType.Byte))
    await nodes["PeerRole"].write_value(st["peer_role"])
    await nodes["PeerServiceLevel"].write_value(ua.Variant(st["peer_sl"], ua.VariantType.Byte))
    await nodes["PeerLastSync"].write_value(ua.Variant(st["peer_last_sync"], ua.VariantType.Double))
    await nodes["Conflicts"].write_value(ua.Variant(st["conflicts"], ua.VariantType.Int64))


def status():
    role = "CATCHING_UP" if st["catching_up"] else st["role"]
    return {"node": NODE, "role": role, "sl": SL[role], "epoch": st["epoch"], "counter": st["counter"],
            "setpoint": st["setpoint"], "last_seq": len(journal), "conflicts": st["conflicts"],
            "peer_acked_seq": st["peer_acked_seq"], "discarded": len(st["discarded"]),
            "discarded_ids": [d["id"] for d in st["discarded"][-50:]], "last_catchup_s": st["last_catchup_s"],
            "last_catchup_ok": st["last_catchup_ok"]}


# -------------------------------------------------------- peer (OPC-UA)

async def peer_client():
    """Return a connected client to the peer's OPC-UA server, or None."""
    c = peer["client"]
    if c is not None:
        return c
    if not PEER:
        return None
    c = Client(PEER, timeout=1)
    try:
        await asyncio.wait_for(c.connect(), 1.5)
    except Exception:
        return None
    peer["client"] = c
    return c


async def peer_drop():
    c, peer["client"] = peer["client"], None
    if c is not None:
        try:
            await asyncio.wait_for(c.disconnect(), 1)
        except Exception:
            pass


async def peer_call(method, arg, timeout):
    c = await peer_client()
    if c is None:
        raise ConnectionError("peer unreachable")
    try:
        obj = c.get_node(f"ns={nodes['ns']};s=PLC")
        meth = c.get_node(f"ns={nodes['ns']};s=PLC.{method}")
        return await asyncio.wait_for(obj.call_method(meth, arg), timeout)
    except Exception:
        await peer_drop()
        raise


async def push(entries, timeout):
    """Replicate state (+ journal entries) to the peer over OPC-UA."""
    payload = {"status": status(), "entries": entries}
    try:
        reply = json.loads(await peer_call("Replicate", json.dumps(payload), timeout))
    except Exception:
        st["peer_role"], st["peer_sl"] = "UNREACHABLE", 0
        return False
    st["peer_role"], st["peer_sl"] = reply["role"], reply["sl"]
    st["peer_last_sync"] = time.time()
    st["peer_acked_seq"] = min(reply["last_seq"], len(journal))
    return reply.get("ok", False) and st["peer_acked_seq"] >= (entries[-1]["seq"] if entries else 0)


async def replicator():
    """Active: push state every 100 ms plus any journal tail the peer lacks."""
    while True:
        await asyncio.sleep(0.1)
        if st["role"] == "ACTIVE" and not st["catching_up"]:
            start = max(0, st["peer_acked_seq"] - OVERLAP)
            await push(journal[start:st["peer_acked_seq"] + 200], 0.5)


async def catch_up():
    t0, ok = time.time(), False
    try:
        for _ in range(50):
            since = max(0, len(journal) - OVERLAP)  # overlap: find a diverged tail too
            body = json.loads(await peer_call("GetJournal", ua.Variant(since, ua.VariantType.Int64), 1.0))
            st["peer_role"], st["peer_sl"] = body["status"]["role"], body["status"]["sl"]
            apply_entries(body["entries"])
            # The process value continues from the highest counter either side has seen.
            st["counter"] = max(st["counter"], body["status"]["counter"])
            if len(body["entries"]) < 500 or body["status"]["last_seq"] <= len(journal):
                ok = True
                break
    except Exception:
        ok = False  # peer down (node loss): serve with what was replicated
    st["catching_up"] = False
    st["last_catchup_s"], st["last_catchup_ok"] = round(time.time() - t0, 3), ok
    save_state()
    log(f"catch-up {'done' if ok else 'skipped (peer unreachable)'} in {st['last_catchup_s']}s: "
        f"counter {st['counter']}, journal {len(journal)}")
    await publish()


async def set_role(role, source):
    if role == st["role"]:
        return
    log(f"role {st['role']} -> {role} ({source})")
    st["role"] = role
    if role == "ACTIVE":
        st["epoch"] += 1
        st["catching_up"] = True
        await publish()
        asyncio.create_task(catch_up())
    else:
        save_state()
        await publish()


# ------------------------------------------------------------- methods

@uamethod
async def m_write_setpoint(parent, value):
    if st["role"] != "ACTIVE" or st["catching_up"]:
        raise BadInvalidState()  # not the active server
    e = {"seq": len(journal) + 1, "id": f"{float(value):.3f}", "value": float(value), "epoch": st["epoch"],
         "origin": NODE, "ts": round(time.time(), 3)}
    if e["id"] in journal_ids:  # retried write of the same value: idempotent
        return ua.Variant(next(j["seq"] for j in journal if j["id"] == e["id"]), ua.VariantType.Int64)
    append_entry(e)
    st["setpoint"] = e["value"]
    save_state()
    await push([e], 0.3)  # synchronous replication; on failure it stays in the tail
    await publish()
    return ua.Variant(e["seq"], ua.VariantType.Int64)


@uamethod
async def m_replicate(parent, payload):
    body = json.loads(payload)
    ok = apply_entries(body.get("entries", []))
    s = body.get("status", {})
    st["peer_role"], st["peer_sl"], st["peer_last_sync"] = s.get("role", "?"), s.get("sl", 0), time.time()
    if st["role"] != "ACTIVE" and "counter" in s:
        st["counter"] = s["counter"]  # hot standby mirrors the process value
        st["epoch"] = max(st["epoch"], s.get("epoch", 0))  # next promotion gets a higher epoch
        st["setpoint"] = s.get("setpoint", st["setpoint"])
        save_state()
    await publish()
    return json.dumps({"ok": ok, **status()})


@uamethod
async def m_get_journal(parent, since):
    return json.dumps({"status": status(), "entries": journal[int(since):int(since) + 500]})


# ------------------------------------------------------- role endpoint

async def role_http(reader, writer):
    """Minimal HTTP endpoint for the keepalived hooks: PUT /role?source=…"""
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
        line = head.split(b"\r\n", 1)[0].decode()
        length = next((int(h.split(b":")[1]) for h in head.split(b"\r\n") if h.lower().startswith(b"content-length")), 0)
        body = (await reader.readexactly(length)).decode().strip().upper() if length else ""
        method, path = line.split(" ")[:2]
        if method == "PUT" and path.startswith("/role"):
            source = "sync" if "source=sync" in path else "notify"
            if not (source == "sync" and time.time() - st["last_notify"] < 3):
                if source == "notify":
                    st["last_notify"] = time.time()
                await set_role("ACTIVE" if body == "MASTER" else "STANDBY", f"keepalived-{source}:{body}")
            out = json.dumps(status())
        elif method == "GET" and path.startswith("/status"):
            out = json.dumps(status())
        else:
            out = "{}"
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(out)}\r\n"
                     f"Connection: close\r\n\r\n{out}".encode())
        await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()


# ---------------------------------------------------------------- main

async def process():
    """The simulated plant: counts while ACTIVE, checkpoints to the PVC."""
    t = 0
    while True:
        await asyncio.sleep(0.1)
        t += 1
        if st["role"] == "ACTIVE" and not st["catching_up"]:
            st["counter"] += 1
            if t % 10 == 0:
                save_state()
        await nodes["Temperature"].write_value(ua.Variant(60 + 5 * math.sin(time.time() / 10), ua.VariantType.Double))
        await nodes["Node"].write_value(NODE)
        await publish()


async def main():
    load()
    srv = Server()
    await srv.init()
    srv.set_endpoint("opc.tcp://0.0.0.0:4840/")
    srv.set_server_name(f"1n1 simulated PLC ({NODE})")
    ns = await srv.register_namespace(NS)
    nodes["ns"] = ns
    plc = await srv.nodes.objects.add_object(ua.NodeId("PLC", ns), ua.QualifiedName("PLC", ns))
    line = await plc.add_object(ua.NodeId("Line1", ns), ua.QualifiedName("Line1", ns))
    srvobj = await plc.add_object(ua.NodeId("Status", ns), ua.QualifiedName("Status", ns))
    for name, parent, init, vt in [
        ("Counter", line, 0, ua.VariantType.Int64), ("Temperature", line, 0.0, ua.VariantType.Double),
        ("Setpoint", line, 0.0, ua.VariantType.Double), ("Sequence", line, 0, ua.VariantType.Int64),
        ("Node", srvobj, NODE, ua.VariantType.String), ("Role", srvobj, "STANDBY", ua.VariantType.String),
        ("Epoch", srvobj, 0, ua.VariantType.Int64), ("Conflicts", srvobj, 0, ua.VariantType.Int64),
        ("PeerRole", srvobj, "UNKNOWN", ua.VariantType.String), ("PeerServiceLevel", srvobj, 0, ua.VariantType.Byte),
        ("PeerLastSync", srvobj, 0.0, ua.VariantType.Double)]:
        nodes[name] = await parent.add_variable(ua.NodeId(f"PLC.{name}", ns), ua.QualifiedName(name, ns),
                                                ua.Variant(init, vt))
    nodes["ServiceLevel"] = srv.get_node(ua.ObjectIds.Server_ServiceLevel)
    # One endpoint (the VIP) and mirrored application state, but sessions and
    # subscriptions are not mirrored and no RedundantServerSet is exposed, so
    # this is neither OPC UA "Transparent" nor non-transparent redundancy
    # (OPC 10000-4 §6.6.2). ServiceLevel carries the active/standby status.
    try:
        await srv.get_node(ua.ObjectIds.Server_ServerRedundancy_RedundancySupport).write_value(
            ua.Variant(ua.RedundancySupport.None_, ua.VariantType.Int32))
    except Exception:
        pass
    for name, fn, ins, outs in [
        ("WriteSetpoint", m_write_setpoint, [ua.VariantType.Double], [ua.VariantType.Int64]),
        ("Replicate", m_replicate, [ua.VariantType.String], [ua.VariantType.String]),
        ("GetJournal", m_get_journal, [ua.VariantType.Int64], [ua.VariantType.String])]:
        await plc.add_method(ua.NodeId(f"PLC.{name}", ns), ua.QualifiedName(name, ns), fn, ins, outs)
    await publish()
    await asyncio.start_server(role_http, "0.0.0.0", ROLE_PORT)
    log(f"start: counter {st['counter']}, journal {len(journal)}, epoch {st['epoch']}, peer {PEER or '-'}")
    async with srv:
        await asyncio.gather(process(), replicator())


if __name__ == "__main__":
    asyncio.run(main())
