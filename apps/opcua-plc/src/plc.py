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

REPLICATION_MODE selects how the two instances reconcile after a split:

* single-writer (default): one journal ordered by seq; on a divergence the
  higher epoch wins (two actives don't yield; a standby defers to the active)
  and the other side's tail is discarded (and reported);
* islands: during a network split each node serves its own plant segment and
  keeps accepting writes. Entries are numbered per origin (oseq) and tracked
  with version vectors, so a merge is a union and loses nothing; the counter
  is a per-node G-counter (sum of increments made on each node); the setpoint
  is last-write-wins on (ts, origin), and concurrent writes are logged as
  setpoint conflicts. Both instances run anti-entropy continuously, whatever
  their role, so they reconverge as soon as they can talk again. Islands is
  also active-active: a STANDBY accepts writes too, so a client that knows
  both servers (OPC UA non-transparent redundancy, tools/opcua_client.py
  DualWatcher) can switch to the surviving node without waiting for
  keepalived. VIP clients only reach the MASTER, so the VIP path is unchanged.

Redundancy nodes (OPC 10000-4 §6.6.2): ServerRedundancy.RedundancySupport is
Hot, ServerUriArray lists both servers' ApplicationUris, and ServiceLevel
follows the Part 4 subranges: 255 ACTIVE, 200 STANDBY in islands (healthy,
accepts writes), 100 STANDBY in single-writer (degraded: read-only), 1 while
catching up (no data). How the two servers keep their data in step, and what
happens in a split, is this application's choice: the spec doesn't define it.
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
OPCUA_PORT = int(os.environ.get("OPCUA_PORT", "4840"))
# ACTIVE is a lease renewed by keepalived's MASTER messages (notify, and the sync
# hook every 2 s). Without a renewal the PLC steps down by itself: during a
# MicroShift stop the hooks can no longer reach it, while its OPC-UA sessions
# can keep running for seconds. 0 disables the lease. Monotonic clock: a wall
# clock step (a resumed VM catching up) must not expire it (FAILURES.md #38).
ROLE_LEASE_S = float(os.environ.get("ROLE_LEASE_S", "3"))
MODE = os.environ.get("REPLICATION_MODE", "single-writer")
ISLANDS = MODE == "islands"
ENDPOINT = os.environ.get("OPCUA_ENDPOINT", "")  # advertised URL (the VIP); binds 0.0.0.0:4840
# The redundant server set, in order; each server's ApplicationUri is urn:1n1:plc:<node>.
REDUNDANT_NODES = [n for n in os.environ.get("REDUNDANT_NODES", "node01,node02").split(",") if n]
# Synchronous replication budget per write (seconds), over an already open
# peer session only: after a node loss the survivor must not wait for a
# reconnect on every write. If it can't replicate in time it acks locally
# (availability first) and anti-entropy sends the entry later.
WRITE_SYNC_S = float(os.environ.get("WRITE_SYNC_S", "0.1"))
NS = "urn:1n1:plc"
STATE_PATH = os.path.join(DATA, "state.json")
JOURNAL_PATH = os.path.join(DATA, "journal.jsonl")
SL = {"ACTIVE": 255, "STANDBY": 200 if ISLANDS else 100, "CATCHING_UP": 1}

st = {"role": "STANDBY", "epoch": 0, "counter": 0, "setpoint": 0.0, "catching_up": False,
      "last_notify": 0.0, "peer_role": "UNKNOWN", "peer_sl": 0, "peer_last_sync": 0.0,
      "peer_acked_seq": 0, "backoff": 50, "lease": 0.0, "conflicts": 0,
      "writes": 0, "repl_calls": 0, "repl_ms": None, "discarded": [], "last_catchup_s": None, "last_catchup_ok": None}
OVERLAP = 50  # recent entries re-sent on push/catch-up so a divergence behind the acked seq is found
journal = []          # journal[i]["seq"] == i + 1
journal_ids = set()
counts = {}           # islands: G-counter, node -> increments made on that node
by_origin = {}        # islands: origin -> entries, by_origin[o][i]["oseq"] == i + 1
isl = {"peer_vv": {}, "sp": None, "sp_conflicts": [], "sp_conflict_count": 0}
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
        counts.update(s.get("counts", {}))
        isl["sp_conflict_count"] = s.get("setpoint_conflicts", 0)
    if ISLANDS:
        if os.path.exists(JOURNAL_PATH):
            with open(JOURNAL_PATH) as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        break
                    if "oseq" in e:
                        i_add(e, persist=False)
        st["counter"] = sum(counts.values())
        return
    if os.path.exists(JOURNAL_PATH):
        with open(JOURNAL_PATH) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    break
                if "seq" not in e:
                    continue  # an islands-mode entry left on the PVC by a mode switch
                if e["seq"] != len(journal) + 1:
                    break  # torn tail
                journal.append(e)
                journal_ids.add(e["id"])


def save_state():
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"counter": st["counter"], "setpoint": st["setpoint"], "epoch": st["epoch"], "counts": counts,
                   "setpoint_conflicts": isl["sp_conflict_count"]}, f)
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
    if st["discarded"]:  # dropped earlier, adopted back: not lost
        st["discarded"] = [d for d in st["discarded"] if d["id"] != e["id"]]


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
    # Report only writes acknowledged here, once each: an entry replicated from
    # the peer is the peer's to report if the peer loses it too.
    known = {d["id"] for d in st["discarded"]}
    own = [e for e in dropped if e.get("origin") == NODE and e["id"] not in known]
    st["discarded"] += [{"id": e["id"], "seq": e["seq"], "epoch": e["epoch"], "origin": e["origin"]} for e in own]
    log(f"journal diverged at seq {seq}: dropped {len(dropped)} entries from epoch {dropped[0]['epoch']} "
        f"({len(own)} acknowledged here)")


def apply_entries(entries, from_active=False):
    """Apply replicated entries. On a divergence the entry from the higher epoch
    wins: the loser's tail is discarded (and reported), so journals converge.
    A standby always defers to the current ACTIVE (from_active): after a split
    the side that kept the VIP may hold the lower epoch, and only it pushes.
    While both are ACTIVE (just after a split heals, before VRRP demotes one)
    neither yields, or the split-promoted side's higher epoch would overwrite
    the VIP holder's history."""
    defer = from_active and st["role"] != "ACTIVE"
    hold = from_active and st["role"] == "ACTIVE"
    for e in sorted(entries, key=lambda x: x["seq"]):
        if e["seq"] <= len(journal):
            mine = journal[e["seq"] - 1]
            if mine["id"] == e["id"]:
                continue
            st["conflicts"] += 1
            if not hold and (defer or e["epoch"] > mine["epoch"]):
                truncate(e["seq"])
            else:
                continue  # ours wins; the peer truncates when it gets our entries
        if e["seq"] != len(journal) + 1:
            return False  # gap; sender resends from our last seq
        if e["id"] in journal_ids:
            # Same value already accepted at another position (client retry
            # across the switch): keep one copy, the later epoch's position wins.
            old = next(j for j in journal if j["id"] == e["id"])
            if not hold and (defer or e["epoch"] > old["epoch"]):
                truncate(old["seq"])
                if e["seq"] != len(journal) + 1:
                    return False
            else:
                continue
        append_entry(e)
        st["setpoint"] = e["value"]
    return True


# ---------------------------------------------------------- islands mode

def vv():
    """Version vector: how many entries we hold from each origin."""
    return {o: len(es) for o, es in by_origin.items()}


def lww_newer(a, b):
    # ts has millisecond resolution: two writes from one origin in the same
    # millisecond tie on (ts, origin); oseq, the origin's own order, breaks it
    # (FAILURES.md #33). The store orders its records the same way.
    return (a["ts"], a["origin"], a["oseq"]) > (b["ts"], b["origin"], b["oseq"])


def i_setpoint(e, record):
    """Last-write-wins register. Two writes are concurrent (a conflict) when
    neither writer had seen the other's entry, e.g. one per island."""
    cur = isl["sp"]
    if cur is not None and cur["origin"] != e["origin"]:
        e_saw_cur = e["vv"].get(cur["origin"], 0) >= cur["oseq"]
        cur_saw_e = cur["vv"].get(e["origin"], 0) >= e["oseq"]
        if record and not e_saw_cur and not cur_saw_e:
            win, lose = (e, cur) if lww_newer(e, cur) else (cur, e)
            isl["sp_conflict_count"] += 1
            isl["sp_conflicts"] = (isl["sp_conflicts"] + [{
                "winner": {k: win[k] for k in ("origin", "id", "ts")},
                "loser": {k: lose[k] for k in ("origin", "id", "ts")}, "at": round(time.time(), 3)}])[-100:]
    if cur is None or lww_newer(e, cur):
        isl["sp"] = e
        st["setpoint"] = e["value"]


def i_add(e, persist=True):
    """Add one entry if it is the next from its origin. Returns True if added."""
    es = by_origin.setdefault(e["origin"], [])
    if e["oseq"] != len(es) + 1:
        return False  # duplicate (already held) or gap (resent later)
    if persist:
        with open(JOURNAL_PATH, "a") as f:
            f.write(json.dumps(e, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    es.append(e)
    journal.append(e)
    journal_ids.add(e["id"])
    i_setpoint(e, record=persist)
    return True


def i_missing(their_vv, limit=500):
    """Entries the holder of `their_vv` lacks (contiguous per origin)."""
    out = []
    for o, es in sorted(by_origin.items()):
        out += es[their_vv.get(o, 0):]
    return out[:limit]


def i_merge(body):
    """Union of entries plus per-node maximum of the G-counter."""
    added = sum(i_add(e) for e in sorted(body.get("entries", []), key=lambda x: (x["origin"], x["oseq"])))
    for o, n in body.get("counts", {}).items():
        if n > counts.get(o, 0):
            counts[o] = n
    st["counter"] = sum(counts.values())
    return added


async def exchange(timeout):
    """One anti-entropy round with the peer, both directions in one call."""
    payload = {"mode": MODE, "status": status(), "vv": vv(), "counts": counts,
               "entries": i_missing(isl["peer_vv"])}
    try:
        reply = json.loads(await peer_call("Replicate", json.dumps(payload), timeout))
    except Exception:
        st["peer_role"], st["peer_sl"] = "UNREACHABLE", 0
        return None
    i_merge(reply)
    isl["peer_vv"] = reply.get("vv", {})
    st["peer_role"], st["peer_sl"] = reply["role"], reply["sl"]
    st["peer_last_sync"] = time.time()
    st["epoch"] = max(st["epoch"], reply.get("epoch", 0))
    save_state()
    return reply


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
    await nodes["SetpointConflicts"].write_value(ua.Variant(isl["sp_conflict_count"], ua.VariantType.Int64))


def status():
    role = "CATCHING_UP" if st["catching_up"] else st["role"]
    out = {"node": NODE, "mode": MODE, "role": role, "sl": SL[role], "epoch": st["epoch"],
           "counter": st["counter"], "setpoint": st["setpoint"], "last_seq": len(journal),
           "conflicts": st["conflicts"], "peer_acked_seq": st["peer_acked_seq"], "discarded": len(st["discarded"]),
           "discarded_ids": [d["id"] for d in st["discarded"][-50:]], "last_catchup_s": st["last_catchup_s"],
           "last_catchup_ok": st["last_catchup_ok"], "peer_role": st["peer_role"],
           "peer_last_sync": st["peer_last_sync"], "writes": st["writes"], "repl_calls": st["repl_calls"],
           "repl_rtt_ms": round(st["repl_ms"], 2) if st["repl_ms"] is not None else None,
           "peer_sync_age_s": round(time.time() - st["peer_last_sync"], 2) if st["peer_last_sync"] else None}
    if ISLANDS:
        pv = isl["peer_vv"]
        out.update(counts=dict(counts), vv=vv(), setpoint_conflicts=isl["sp_conflict_count"],
                   setpoint_conflict_log=isl["sp_conflicts"][-20:],
                   peer_acked_seq=sum(min(pv.get(o, 0), n) for o, n in vv().items()),
                   setpoint_origin=isl["sp"]["origin"] if isl["sp"] else None)
    return out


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
        # In the background: a write that timed out on a silent peer must not
        # also wait for this disconnect before it acks (client failover budget).
        async def close():
            try:
                await asyncio.wait_for(c.disconnect(), 1)
            except Exception:
                pass
        asyncio.create_task(close())


async def peer_call(method, arg, timeout):
    c = await peer_client()
    if c is None:
        raise ConnectionError("peer unreachable")
    try:
        obj = c.get_node(f"ns={nodes['ns']};s=PLC")
        meth = c.get_node(f"ns={nodes['ns']};s=PLC.{method}")
        t0 = time.time()
        out = await asyncio.wait_for(obj.call_method(meth, arg), timeout)
        ms = (time.time() - t0) * 1000  # replication round trip, as a moving average
        st["repl_ms"] = ms if st["repl_ms"] is None else 0.8 * st["repl_ms"] + 0.2 * ms
        st["repl_calls"] += 1
        return out
    except Exception:
        await peer_drop()
        raise


async def push(entries, timeout):
    """Replicate state (+ journal entries) to the peer over OPC-UA. `prev` names
    the entry just before the batch; if the peer holds a different one there,
    the histories diverged further back and the sender backs off (doubling)
    until it finds the common prefix."""
    first = entries[0]["seq"] if entries else len(journal) + 1
    prev = {"seq": first - 1, "id": journal[first - 2]["id"] if first >= 2 else None}
    payload = {"status": status(), "entries": entries, "prev": prev}
    try:
        reply = json.loads(await peer_call("Replicate", json.dumps(payload), timeout))
    except Exception:
        st["peer_role"], st["peer_sl"] = "UNREACHABLE", 0
        return False
    st["peer_role"], st["peer_sl"] = reply["role"], reply["sl"]
    st["peer_last_sync"] = time.time()
    if reply.get("diverged"):
        st["peer_acked_seq"] = max(0, prev["seq"] - st["backoff"])
        st["backoff"] = min(st["backoff"] * 2, len(journal) + 1)
        return False
    st["backoff"] = OVERLAP
    st["peer_acked_seq"] = min(reply["last_seq"], len(journal))
    return reply.get("ok", False) and st["peer_acked_seq"] >= (entries[-1]["seq"] if entries else 0)


async def replicator():
    """Active: push state every 100 ms plus any journal tail the peer lacks.
    Islands: anti-entropy in any role (100 ms when active, 1 s otherwise)."""
    t = 0
    while True:
        await asyncio.sleep(0.1)
        t += 1
        if ISLANDS:
            if not st["catching_up"] and (st["role"] == "ACTIVE" or t % 10 == 0):
                await exchange(0.5)
            continue
        if st["role"] == "ACTIVE" and not st["catching_up"]:
            start = max(0, st["peer_acked_seq"] - OVERLAP)
            await push(journal[start:st["peer_acked_seq"] + 200], 0.5)


async def catch_up():
    t0, ok = time.time(), False
    if ISLANDS:
        for _ in range(50):
            reply = await exchange(1.0)
            if reply is None:
                break
            if len(reply.get("entries", [])) < 500 and not i_missing(isl["peer_vv"]):
                ok = True
                break
    try:
        for _ in range(50 if not ISLANDS else 0):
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
        if ISLANDS:
            # Active-active: as STANDBY this node already took writes and merged
            # with its peer every second, so promotion doesn't stop writes for a
            # catch-up. That stop cost ~1 s of ServiceLevel 1 on the only node a
            # direct client could reach when the peer was lost (FAILURES.md #38).
            await publish()
            asyncio.create_task(exchange(1.0))
            return
        st["catching_up"] = True
        await publish()
        asyncio.create_task(catch_up())
    else:
        save_state()
        await publish()


# ------------------------------------------------------------- methods

@uamethod
async def m_write_setpoint(parent, value):
    # Islands is active-active: any role takes writes, except while catching up.
    if st["catching_up"] or (st["role"] != "ACTIVE" and not ISLANDS):
        raise BadInvalidState()  # not a server that takes writes now
    st["writes"] += 1
    if ISLANDS:
        sid = f"{float(value):.3f}"
        if sid not in journal_ids:  # a retried write of the same value is idempotent
            i_add({"origin": NODE, "oseq": len(by_origin.get(NODE, [])) + 1, "id": sid, "value": float(value),
                   "ts": round(time.time(), 3), "epoch": st["epoch"], "vv": vv()})
            save_state()
            if peer["client"] is not None:  # synchronous replication over an open session only
                await exchange(WRITE_SYNC_S)
            await publish()
        return ua.Variant(len(journal), ua.VariantType.Int64)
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
    if ISLANDS:
        i_merge(body)
        s = body.get("status", {})
        st["peer_role"], st["peer_sl"], st["peer_last_sync"] = s.get("role", "?"), s.get("sl", 0), time.time()
        st["epoch"] = max(st["epoch"], s.get("epoch", 0))
        isl["peer_vv"] = body.get("vv", {})
        save_state()
        await publish()
        return json.dumps({"ok": True, **status(), "vv": vv(), "counts": counts,
                           "entries": i_missing(body.get("vv", {}))})
    s = body.get("status", {})
    from_active = s.get("role") == "ACTIVE"
    prev = body.get("prev") or {}
    if 0 < prev.get("seq", 0) <= len(journal) and journal[prev["seq"] - 1]["id"] != prev["id"]:
        st["peer_role"], st["peer_sl"], st["peer_last_sync"] = s.get("role", "?"), s.get("sl", 0), time.time()
        return json.dumps({"ok": False, "diverged": True, **status()})
    ok = apply_entries(body.get("entries", []), from_active=from_active)
    if ok and from_active and st["role"] != "ACTIVE" and len(journal) > s.get("last_seq", len(journal)):
        truncate(s["last_seq"] + 1)  # a tail the active never had (written here during a split)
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
    j = sorted(journal, key=lambda e: (e["ts"], e["origin"], e["oseq"])) if ISLANDS else journal
    return json.dumps({"status": status(), "entries": j[int(since):int(since) + 500]})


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
            if body == "MASTER":
                st["lease"] = time.monotonic() + ROLE_LEASE_S
            if not (source == "sync" and time.monotonic() - st["last_notify"] < 3):
                if source == "notify":
                    st["last_notify"] = time.monotonic()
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
        if ROLE_LEASE_S and st["role"] == "ACTIVE" and time.monotonic() > st["lease"]:
            await set_role("STANDBY", "lease expired: no MASTER from keepalived")
        if st["role"] == "ACTIVE" and not st["catching_up"]:
            if ISLANDS:
                counts[NODE] = counts.get(NODE, 0) + 1
                st["counter"] = sum(counts.values())
            else:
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
    # Advertise the VIP (clients connect there) while listening on all addresses.
    srv.set_endpoint(ENDPOINT or f"opc.tcp://0.0.0.0:{OPCUA_PORT}/")
    srv.socket_address = ("0.0.0.0", OPCUA_PORT)
    srv.set_server_name(f"1n1 simulated PLC ({NODE})")
    await srv.set_application_uri(f"urn:1n1:plc:{NODE}")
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
        ("SetpointConflicts", srvobj, 0, ua.VariantType.Int64),
        ("PeerRole", srvobj, "UNKNOWN", ua.VariantType.String), ("PeerServiceLevel", srvobj, 0, ua.VariantType.Byte),
        ("PeerLastSync", srvobj, 0.0, ua.VariantType.Double)]:
        nodes[name] = await parent.add_variable(ua.NodeId(f"PLC.{name}", ns), ua.QualifiedName(name, ns),
                                                ua.Variant(init, vt))
    nodes["ServiceLevel"] = srv.get_node(ua.ObjectIds.Server_ServiceLevel)
    # Non-transparent redundancy nodes (OPC 10000-4 §6.6.2.4): clients that know
    # both servers pick the one with the highest ServiceLevel. Sessions and
    # subscriptions are not mirrored between the servers (that would be
    # HotAndMirrored or Transparent); VIP clients just follow keepalived.
    # ServerUriArray is added as a property of the standard ServerRedundancy
    # object, whose type stays ServerRedundancyType.
    red = srv.get_node(ua.ObjectIds.Server_ServerRedundancy)
    await srv.get_node(ua.ObjectIds.Server_ServerRedundancy_RedundancySupport).write_value(
        ua.Variant(ua.RedundancySupport.Hot, ua.VariantType.Int32))
    await red.add_property(0, "ServerUriArray", ua.Variant([f"urn:1n1:plc:{n}" for n in REDUNDANT_NODES],
                                                            ua.VariantType.String))
    for name, fn, ins, outs in [
        ("WriteSetpoint", m_write_setpoint, [ua.VariantType.Double], [ua.VariantType.Int64]),
        ("Replicate", m_replicate, [ua.VariantType.String], [ua.VariantType.String]),
        ("GetJournal", m_get_journal, [ua.VariantType.Int64], [ua.VariantType.String])]:
        await plc.add_method(ua.NodeId(f"PLC.{name}", ns), ua.QualifiedName(name, ns), fn, ins, outs)
    await publish()
    await asyncio.start_server(role_http, "0.0.0.0", ROLE_PORT)
    log(f"start ({MODE}): counter {st['counter']}, journal {len(journal)}, epoch {st['epoch']}, peer {PEER or '-'}")
    if ISLANDS:
        # A STANDBY takes writes in islands mode, so it reports "no data"
        # (ServiceLevel 1) until it has merged what its peer holds, or found
        # the peer unreachable, before it advertises itself as healthy.
        st["catching_up"] = True
        await publish()
        asyncio.create_task(catch_up())
    async with srv:
        await asyncio.gather(process(), replicator())


if __name__ == "__main__":
    asyncio.run(main())
