"""Replicated record store for the 1+1 MicroShift stateful test.

One instance runs on each node. The ACTIVE instance (the one behind the
keepalived VIP) accepts writes, persists them to an append-only log on its
PVC and replicates them to the peer instance. On promotion an instance
catches up from its peer before accepting writes, so a planned failover and
failback lose no acknowledged data.

Availability first: when the peer is unreachable writes are still
acknowledged and replicated later. Such a write is lost if this node then
fails for good before the peer is back. REPLICATION_MODE decides what happens to
records written on both sides of a split:

* single-writer (default): one log ordered by seq. On a divergence a standby
  defers to the current ACTIVE, two ACTIVEs don't yield, and during catch-up
  the higher epoch wins; the losing tail is discarded and reported (stats:
  discarded), never silently.
* islands: each node keeps serving its own segment. Records are numbered per
  origin (oseq) and exchanged by version vector in both directions, in any
  role, so after the split both logs hold the union of all records.

Role signal: keepalived only. Its notify hooks push state changes
(PUT /role?source=notify) and a vrrp_script re-sends the current state every
2 s (source=sync), which covers pod restarts and missed hooks. (Asking the VIP
"who is serving" from inside the cluster is not reliable: OVN-Kubernetes can
answer a pod's request to the VIP locally.)

Stdlib only; runs on registry.access.redhat.com/hi/python:3.15 (Red Hat Hardened Images).
"""
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

NODE = os.environ.get("NODE_NAME", "unknown")
PEER_URL = os.environ.get("PEER_URL", "").rstrip("/")
DATA = os.environ.get("DATA_DIR", "/data")
PORT = int(os.environ.get("PORT", "8080"))
LOG_PATH = os.path.join(DATA, "log.jsonl")
META_PATH = os.path.join(DATA, "meta.json")
CATCHUP_TIMEOUT = float(os.environ.get("CATCHUP_TIMEOUT_S", "5"))
PUSH_TIMEOUT = float(os.environ.get("PUSH_TIMEOUT_S", "0.3"))
BATCH = 500
MODE = os.environ.get("REPLICATION_MODE", "single-writer")
ISLANDS = MODE == "islands"

lock = threading.RLock()
records = []  # records[i]["seq"] == i + 1
by_id = {}
by_origin = {}  # islands: origin -> records, by_origin[o][i]["oseq"] == i + 1
view = {"sorted": None}  # islands: records ordered by (ts, origin, oseq), cached
discarded = {}  # id -> record info: this node's own acknowledged writes it had to drop
state = {
    "role": "STANDBY", "role_source": "start", "role_changes": 0, "epoch": 0,
    "peer_acked_seq": 0, "peer_reachable": None, "conflicts": 0,
    "catching_up": False, "last_catchup_s": None, "last_catchup_ok": None,
    "started": time.time(), "last_notify": 0.0, "peer_vv": {}, "backoff": 50,
    # application metrics (GET /stats)
    "writes": 0, "repl_calls": 0, "repl_ms": None, "peer_ok_at": 0.0,
}


# ------------------------------------------------------------------ storage

def load():
    os.makedirs(DATA, exist_ok=True)
    if os.path.exists(META_PATH):
        with open(META_PATH) as f:
            state["epoch"] = json.load(f).get("epoch", 0)
    if os.path.exists(LOG_PATH):
        with open(LOG_PATH) as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    break  # torn last line after a crash
                if ISLANDS:
                    if "oseq" in rec:
                        i_add(rec, persist=False)
                    continue
                if "seq" not in rec:
                    continue  # an islands-mode record left on the PVC by a mode switch
                if rec["seq"] != len(records) + 1:
                    break
                records.append(rec)
                by_id[rec["id"]] = rec


def save_meta():
    tmp = META_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"epoch": state["epoch"]}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, META_PATH)


def append(rec):
    """Durably append one record (caller holds the lock)."""
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())
    records.append(rec)
    by_id[rec["id"]] = rec
    discarded.pop(rec["id"], None)  # dropped earlier, adopted back: not lost
    if rec["epoch"] > state["epoch"]:
        state["epoch"] = rec["epoch"]
        save_meta()


def truncate(seq):
    """Drop our records from `seq` on (losing side of a divergence); report them."""
    dropped = records[seq - 1:]
    del records[seq - 1:]
    tmp = LOG_PATH + ".tmp"
    with open(tmp, "w") as f:
        for r in records:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, LOG_PATH)
    by_id.clear()
    by_id.update((r["id"], r) for r in records)
    state["peer_acked_seq"] = min(state["peer_acked_seq"], len(records))
    # Report only our own clients' writes: a record replicated from the peer
    # is still the peer's to report if the peer loses it too. Counting every
    # dropped record double-counted a tail dropped, re-adopted and dropped again.
    own = [r for r in dropped if r.get("origin") == NODE]
    discarded.update((r["id"], {"seq": r["seq"], "epoch": r["epoch"]}) for r in own)
    log(f"log diverged at seq {seq}: dropped {len(dropped)} records from epoch {dropped[0]['epoch']} "
        f"({len(own)} acknowledged here)")


def apply(batch, from_active=False):
    """Apply replicated records in order. Returns None, or our last_seq on a gap.
    On a divergence a standby defers to the ACTIVE sender (after a split the side
    that kept the VIP may hold the lower epoch). While both are ACTIVE (the
    moments after a split heals, before VRRP demotes one) neither yields: the
    higher-epoch rule there let the split-promoted side overwrite the VIP
    holder's history. Otherwise (catch-up) the higher epoch wins."""
    with lock:
        defer = from_active and state["role"] != "ACTIVE"
        hold = from_active and state["role"] == "ACTIVE"
        for rec in sorted(batch, key=lambda r: r["seq"]):
            seq = rec["seq"]
            if seq <= len(records):
                mine = records[seq - 1]
                if mine["id"] == rec["id"]:
                    continue
                state["conflicts"] += 1
                if hold or not (defer or rec["epoch"] > mine["epoch"]):
                    continue  # ours wins; the peer truncates when it gets our records
                truncate(seq)
            if seq != len(records) + 1:
                return len(records)
            if rec["id"] in by_id:
                old = by_id[rec["id"]]
                if hold or not (defer or rec["epoch"] > old["epoch"]):
                    continue
                truncate(old["seq"])  # same record at another position: keep the winner's
                if seq != len(records) + 1:
                    return len(records)
            append(rec)
    return None


# ------------------------------------------------------------- islands mode

def vv():
    return {o: len(rs) for o, rs in by_origin.items()}


def i_add(rec, persist=True):
    """Add a record if it is the next one from its origin (caller holds the lock)."""
    rs = by_origin.setdefault(rec["origin"], [])
    if rec["oseq"] != len(rs) + 1:
        return False
    if persist:
        with open(LOG_PATH, "a") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    rs.append(rec)
    by_id[rec["id"]] = rec
    view["sorted"] = None
    state["epoch"] = max(state["epoch"], rec.get("epoch", 0))
    return True


def i_sorted():
    """All records in a deterministic order (same on both nodes once converged)."""
    if view["sorted"] is None:
        allr = sorted((r for rs in by_origin.values() for r in rs), key=lambda r: (r["ts"], r["origin"], r["oseq"]))
        view["sorted"] = [dict(r, seq=i + 1) for i, r in enumerate(allr)]
    return view["sorted"]


def i_missing(their_vv, limit=BATCH):
    out = []
    for o, rs in sorted(by_origin.items()):
        out += rs[their_vv.get(o, 0):]
    return out[:limit]


def i_merge(batch):
    with lock:
        return sum(i_add(r) for r in sorted(batch, key=lambda r: (r["origin"], r["oseq"])))


def exchange(timeout):
    """One anti-entropy round: send what the peer lacks, receive what we lack."""
    if not PEER_URL:
        return None
    with lock:
        body = {"from": NODE, "mode": MODE, "vv": vv(), "records": i_missing(state["peer_vv"])}
    t0 = time.time()
    try:
        code, reply = http("POST", f"{PEER_URL}/replicate", body, timeout)
    except (OSError, ValueError):
        state["peer_reachable"] = False
        return None
    state["peer_reachable"] = True
    repl_ok(t0)
    if code != 200:
        return None
    i_merge(reply.get("records", []))
    state["peer_vv"] = reply.get("vv", {})
    return reply


# ------------------------------------------------------------- peer traffic

def http(method, url, body=None, timeout=1.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def repl_ok(t0):
    """Record one successful replication call (round trip as a moving average)."""
    ms = (time.time() - t0) * 1000
    state["repl_ms"] = ms if state["repl_ms"] is None else 0.8 * state["repl_ms"] + 0.2 * ms
    state["repl_calls"] += 1
    state["peer_ok_at"] = time.time()


def push(batch, timeout):
    """Send records to the peer; update peer_acked_seq. True if the peer has them."""
    if not PEER_URL:
        return False
    if ISLANDS:
        return exchange(timeout) is not None
    # `prev` names the record just before the batch: if the peer holds a
    # different one there, the logs diverged further back and we back off
    # (doubling) until we find the common prefix. `last_seq` lets a standby
    # drop a tail we never had.
    with lock:
        first = batch[0]["seq"] if batch else len(records) + 1
        prev = {"seq": first - 1, "id": records[first - 2]["id"] if first >= 2 else None}
        mine = len(records)
    t0 = time.time()
    try:
        code, body = http("POST", f"{PEER_URL}/replicate", {"from": NODE, "role": state["role"], "records": batch,
                                                             "prev": prev, "last_seq": mine}, timeout)
    except (OSError, ValueError):
        state["peer_reachable"] = False
        return False
    state["peer_reachable"] = True
    repl_ok(t0)
    with lock:
        if body.get("diverged"):
            state["peer_acked_seq"] = max(0, prev["seq"] - state["backoff"])
            state["backoff"] = min(state["backoff"] * 2, len(records) + 1)
            return False
        state["backoff"] = 50
        peer_last = min(body.get("last_seq", 0), len(records))
        if code in (200, 409):
            state["peer_acked_seq"] = peer_last
    return code == 200 and peer_last >= (batch[-1]["seq"] if batch else 0)


def replicator():
    while True:
        time.sleep(0.5)
        if ISLANDS:
            exchange(2.0)  # any role: reconverge as soon as the peer is reachable
            continue
        if state["role"] != "ACTIVE":
            continue  # single writer: only the active pushes
        with lock:
            start = state["peer_acked_seq"]
            batch = records[start:start + BATCH]
        push(batch, 2.0)  # also when empty: checks that the peer's log matches ours


def catch_up():
    """Pull everything the peer has that we lack, before serving as ACTIVE."""
    t0, ok, errors = time.time(), False, 0
    while ISLANDS and time.time() - t0 < CATCHUP_TIMEOUT:
        reply = exchange(0.5)
        if reply is None:
            errors += 1
            if errors >= 2:
                break
            continue
        if len(reply.get("records", [])) < BATCH:
            ok = True
            break
    while not ISLANDS and time.time() - t0 < CATCHUP_TIMEOUT:
        with lock:
            since = len(records)
        try:
            code, body = http("GET", f"{PEER_URL}/records?since={since}&limit={BATCH}", timeout=0.5)
            errors = 0
        except (OSError, ValueError):
            # A peer that is down (node lost) must not hold up the failover:
            # give up after two failed connections, replicate later.
            errors += 1
            if errors >= 2:
                break
            time.sleep(0.1)
            continue
        if code != 200:
            time.sleep(0.2)
            continue
        batch = body.get("records", [])
        if batch:
            apply(batch)
        if not batch or body.get("last_seq", 0) <= len(records):
            ok = True
            break
    with lock:
        state["catching_up"] = False
        state["last_catchup_s"] = round(time.time() - t0, 3)
        state["last_catchup_ok"] = ok
        log(f"catch-up {'done' if ok else 'gave up (peer unreachable)'} in {state['last_catchup_s']}s, "
            f"records={len(by_id)}")


def set_role(role, source):
    with lock:
        if role == state["role"]:
            return
        log(f"role {state['role']} -> {role} ({source})")
        state.update(role=role, role_source=source, role_changes=state["role_changes"] + 1)
        if role == "ACTIVE":
            state["epoch"] += 1
            save_meta()
            if PEER_URL:
                state["catching_up"] = True
                threading.Thread(target=catch_up, daemon=True).start()


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {NODE} {msg}", flush=True)


# ---------------------------------------------------------------- HTTP API

def all_records():
    return i_sorted() if ISLANDS else records


def stats():
    with lock:
        recs = all_records()
        ids = "\n".join(r["id"] for r in recs)
        acked = sum(min(state["peer_vv"].get(o, 0), n) for o, n in vv().items()) if ISLANDS else state["peer_acked_seq"]
        return {
            "node": NODE, "mode": MODE, "role": state["role"], "role_source": state["role_source"],
            "role_changes": state["role_changes"], "epoch": state["epoch"],
            "last_seq": len(recs), "count": len(by_id),
            "ids_sha256": hashlib.sha256(ids.encode()).hexdigest(),
            "peer_acked_seq": acked, "lag": len(recs) - acked, "vv": vv() if ISLANDS else None,
            "discarded": len(discarded), "discarded_ids": list(discarded)[-50:],
            "peer_reachable": state["peer_reachable"], "conflicts": state["conflicts"],
            "catching_up": state["catching_up"], "last_catchup_s": state["last_catchup_s"],
            "last_catchup_ok": state["last_catchup_ok"],
            "writes": state["writes"], "repl_calls": state["repl_calls"],
            "repl_rtt_ms": round(state["repl_ms"], 2) if state["repl_ms"] is not None else None,
            "peer_sync_age_s": round(time.time() - state["peer_ok_at"], 2) if state["peer_ok_at"] else None,
        }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/healthz":
            return self.reply(200, {"ok": True})
        if u.path == "/whoami":
            return self.reply(200, {"node": NODE})
        if u.path == "/stats":
            return self.reply(200, stats())
        if u.path == "/records":
            since = int(q.get("since", ["0"])[0])
            limit = int(q.get("limit", ["1000"])[0])
            with lock:
                recs = all_records()
                return self.reply(200, {"node": NODE, "last_seq": len(recs),
                                        "records": recs[since:since + limit]})
        self.reply(404, {"error": "not found"})

    def do_PUT(self):
        u = urlparse(self.path)
        if u.path != "/role":
            return self.reply(404, {"error": "not found"})
        vrrp = self.body().decode().strip().upper()
        source = parse_qs(u.query).get("source", ["notify"])[0]
        if source == "sync" and time.time() - state["last_notify"] < 3:
            # A periodic re-send may have read the state just before a
            # transition; the notify hook is authoritative for a few seconds.
            return self.reply(200, {"role": state["role"], "ignored": True})
        if source != "sync":
            state["last_notify"] = time.time()
        set_role("ACTIVE" if vrrp == "MASTER" else "STANDBY", f"keepalived-{source}:{vrrp}")
        self.reply(200, {"role": state["role"]})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            payload = json.loads(self.body() or b"{}")
        except ValueError:
            return self.reply(400, {"error": "bad json"})
        if path == "/replicate" and ISLANDS:
            i_merge(payload.get("records", []))
            with lock:
                state["peer_vv"] = payload.get("vv", {})
                body = {"node": NODE, "vv": vv(), "records": i_missing(payload.get("vv", {}))}
            return self.reply(200, body)
        if path == "/replicate":
            from_active = payload.get("role") == "ACTIVE"
            prev = payload.get("prev") or {}
            with lock:
                if 0 < prev.get("seq", 0) <= len(records) and records[prev["seq"] - 1]["id"] != prev["id"]:
                    return self.reply(409, {"node": NODE, "last_seq": len(records), "diverged": True})
            gap = apply(payload.get("records", []), from_active=from_active)
            with lock:
                if (gap is None and from_active and state["role"] != "ACTIVE"
                        and len(records) > payload.get("last_seq", len(records))):
                    truncate(payload["last_seq"] + 1)  # a tail the active never had (written during a split)
                body = {"node": NODE, "last_seq": len(records), "conflicts": state["conflicts"]}
            return self.reply(409 if gap is not None else 200, body)
        if path != "/records":
            return self.reply(404, {"error": "not found"})
        rid = str(payload.get("id", ""))
        if not rid:
            return self.reply(400, {"error": "id required"})
        with lock:
            if state["role"] != "ACTIVE" or state["catching_up"]:
                return self.reply(503, {"error": "not serving", "node": NODE, "role": state["role"],
                                        "catching_up": state["catching_up"]})
            if rid in by_id:  # retried write: idempotent
                rec = by_id[rid]
                return self.reply(200, {"seq": rec.get("seq", rec.get("oseq")), "node": NODE, "epoch": rec["epoch"],
                                        "replicated": rec.get("seq", 0) <= state["peer_acked_seq"],
                                        "duplicate": True})
            state["writes"] += 1
            if ISLANDS:
                rec = {"origin": NODE, "oseq": len(by_origin.get(NODE, [])) + 1, "id": rid,
                       "epoch": state["epoch"], "ts": round(time.time(), 3), "value": payload.get("value")}
                i_add(rec)
            else:
                rec = {"seq": len(records) + 1, "id": rid, "epoch": state["epoch"], "origin": NODE,
                       "ts": round(time.time(), 3), "value": payload.get("value")}
                append(rec)
        replicated = push([rec], PUSH_TIMEOUT)
        self.reply(200, {"seq": rec.get("seq", rec.get("oseq")), "node": NODE, "epoch": rec["epoch"],
                         "replicated": replicated})


def main():
    load()
    log(f"start ({MODE}): {len(by_id)} records, epoch {state['epoch']}, peer {PEER_URL or '-'}")
    threading.Thread(target=replicator, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
