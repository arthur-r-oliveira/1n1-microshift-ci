"""Replicated record store for the 1+1 MicroShift stateful test.

One instance runs on each node. The ACTIVE instance (the one behind the
keepalived VIP) accepts writes, persists them to an append-only log on its
PVC and replicates them to the peer instance. On promotion an instance
catches up from its peer before accepting writes, so service fails over and
back without losing acknowledged data.

Availability first: when the peer is unreachable writes are still
acknowledged and replicated later. Conflicting records (same sequence number,
different id, i.e. both nodes accepted writes during a split) are counted and
reported, never silently overwritten.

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

lock = threading.RLock()
records = []  # records[i]["seq"] == i + 1
by_id = {}
state = {
    "role": "STANDBY", "role_source": "start", "role_changes": 0, "epoch": 0,
    "peer_acked_seq": 0, "peer_reachable": None, "conflicts": 0,
    "catching_up": False, "last_catchup_s": None, "last_catchup_ok": None,
    "started": time.time(), "last_notify": 0.0,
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
    if rec["epoch"] > state["epoch"]:
        state["epoch"] = rec["epoch"]
        save_meta()


def apply(batch):
    """Apply replicated records in order. Returns None, or our last_seq on a gap."""
    with lock:
        for rec in sorted(batch, key=lambda r: r["seq"]):
            seq = rec["seq"]
            if seq <= len(records):
                if records[seq - 1]["id"] != rec["id"]:
                    state["conflicts"] += 1
                continue
            if seq != len(records) + 1:
                return len(records)
            if rec["id"] in by_id:
                state["conflicts"] += 1
                continue
            append(rec)
    return None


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


def push(batch, timeout):
    """Send records to the peer; update peer_acked_seq. True if the peer has them."""
    if not PEER_URL or not batch:
        return False
    try:
        code, body = http("POST", f"{PEER_URL}/replicate", {"from": NODE, "records": batch}, timeout)
    except (OSError, ValueError):
        state["peer_reachable"] = False
        return False
    state["peer_reachable"] = True
    with lock:
        peer_last = min(body.get("last_seq", 0), len(records))
        if code in (200, 409):
            state["peer_acked_seq"] = peer_last
    return code == 200 and peer_last >= batch[-1]["seq"]


def replicator():
    while True:
        time.sleep(0.5)
        with lock:
            start = state["peer_acked_seq"]
            batch = records[start:start + BATCH]
        if batch:
            push(batch, 2.0)


def catch_up():
    """Pull everything the peer has that we lack, before serving as ACTIVE."""
    t0, ok, errors = time.time(), False, 0
    while time.time() - t0 < CATCHUP_TIMEOUT:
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
            f"last_seq={len(records)}")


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

def stats():
    with lock:
        ids = "\n".join(r["id"] for r in records)
        return {
            "node": NODE, "role": state["role"], "role_source": state["role_source"],
            "role_changes": state["role_changes"], "epoch": state["epoch"],
            "last_seq": len(records), "count": len(by_id),
            "ids_sha256": hashlib.sha256(ids.encode()).hexdigest(),
            "peer_acked_seq": state["peer_acked_seq"], "lag": len(records) - state["peer_acked_seq"],
            "peer_reachable": state["peer_reachable"], "conflicts": state["conflicts"],
            "catching_up": state["catching_up"], "last_catchup_s": state["last_catchup_s"],
            "last_catchup_ok": state["last_catchup_ok"],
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
                return self.reply(200, {"node": NODE, "last_seq": len(records),
                                        "records": records[since:since + limit]})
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
        if path == "/replicate":
            gap = apply(payload.get("records", []))
            with lock:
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
                return self.reply(200, {"seq": rec["seq"], "node": NODE, "epoch": rec["epoch"],
                                        "replicated": rec["seq"] <= state["peer_acked_seq"],
                                        "duplicate": True})
            rec = {"seq": len(records) + 1, "id": rid, "epoch": state["epoch"], "origin": NODE,
                   "ts": round(time.time(), 3), "value": payload.get("value")}
            append(rec)
        replicated = push([rec], PUSH_TIMEOUT)
        self.reply(200, {"seq": rec["seq"], "node": NODE, "epoch": rec["epoch"], "replicated": replicated})


def main():
    load()
    log(f"start: {len(records)} records, epoch {state['epoch']}, peer {PEER_URL or '-'}")
    threading.Thread(target=replicator, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
