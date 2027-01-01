"""keepalived hooks (ansible/roles/keepalived/templates/*.py.j2), rendered and run.

They replaced shell scripts that used curl --connect-timeout 0.3 -m 0.5, so
the checks here pin the same behaviour: what is sent where, in which order,
exit codes, and that a silent peer costs at most the 0.5 s budget.
"""
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jinja2
import pytest

from conftest import REPO

TEMPLATES = REPO / "ansible/roles/keepalived/templates"
BUDGET_S = 0.5


class Recorder(ThreadingHTTPServer):
    """HTTP server that records requests and answers with a fixed status."""

    def __init__(self, status=200):
        self.status, self.requests = status, []
        super().__init__(("127.0.0.1", 0), self.Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            n = int(self.headers.get("Content-Length") or 0)
            self.server.requests.append((time.monotonic(), self.command, self.path,
                                         self.headers.get("Content-Type"), self.rfile.read(n).decode()))
            self.send_response(self.server.status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_PUT = _answer

        def log_message(self, *a):
            pass

    @property
    def port(self):
        return self.server_address[1]


@pytest.fixture
def servers():
    made = []

    def make(status=200):
        made.append(Recorder(status))
        return made[-1]
    yield make
    for s in made:
        s.shutdown()
        s.server_close()


@pytest.fixture
def silent():
    """A port that accepts connections and never answers (a hung peer)."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(8)
    yield s.getsockname()[1]
    s.close()


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def render(tmp_path, name, **ctx):
    src = jinja2.Environment(undefined=jinja2.StrictUndefined).from_string((TEMPLATES / name).read_text())
    path = tmp_path / name.removesuffix(".j2")
    path.write_text(src.render(ansible_default_ipv4={"address": "127.0.0.1"}, **ctx))
    return path


def run(script, *args, path_dir=None):
    env = dict(os.environ)
    if path_dir:
        env["PATH"] = f"{path_dir}{os.pathsep}{env['PATH']}"
    t0 = time.monotonic()
    r = subprocess.run([sys.executable, "-sS", str(script), *args], env=env, timeout=10,
                       capture_output=True, text=True)
    return r.returncode, time.monotonic() - t0


@pytest.fixture
def systemctl(tmp_path):
    """Fake systemctl on PATH: 'is-active microshift' answers per state['active']."""
    d = tmp_path / "bin"
    d.mkdir()
    flag = tmp_path / "microshift-active"

    def set_active(active):
        flag.write_text("1" if active else "0")
        exe = d / "systemctl"
        exe.write_text(f"#!{sys.executable}\nimport sys\n"
                       f"sys.exit(0 if open({str(flag)!r}).read() == '1' and 'microshift' in sys.argv else 3)\n")
        exe.chmod(0o755)
        return d
    return set_active


def test_check_passes_when_microshift_active_and_router_answers(tmp_path, servers, systemctl):
    for status in (200, 503):  # any HTTP status means the router is serving
        router = servers(status)
        script = render(tmp_path, "microshift_check.py.j2", keepalived_router_port=router.port)
        assert run(script, path_dir=systemctl(True))[0] == 0
        assert [r[1:3] for r in router.requests] == [("GET", "/")]


def test_check_fails_when_microshift_inactive(tmp_path, servers, systemctl):
    router = servers()
    script = render(tmp_path, "microshift_check.py.j2", keepalived_router_port=router.port)
    assert run(script, path_dir=systemctl(False))[0] == 1
    assert router.requests == []  # MicroShift is checked first


def test_check_fails_when_router_closed_or_silent(tmp_path, silent, systemctl):
    bin_dir = systemctl(True)
    closed = render(tmp_path, "microshift_check.py.j2", keepalived_router_port=closed_port())
    assert run(closed, path_dir=bin_dir)[0] == 1
    hung = render(tmp_path, "microshift_check.py.j2", keepalived_router_port=silent)
    rc, took = run(hung, path_dir=bin_dir)
    assert rc == 1
    assert took < BUDGET_S + 0.5  # the 0.5 s budget plus interpreter start-up


def test_notify_records_state_and_pushes_to_plc_then_store(tmp_path, servers):
    plc, store = servers(), servers()
    state = tmp_path / "role"
    script = render(tmp_path, "app_role.py.j2", plc_role_nodeport=plc.port, store_nodeport=store.port,
                    keepalived_role_state_file=str(state))
    assert run(script, "MASTER")[0] == 0
    assert state.read_text() == "MASTER\n"
    for srv in (plc, store):
        assert [r[1:] for r in srv.requests] == [
            ("PUT", "/role?source=notify", "application/x-www-form-urlencoded", "MASTER")]
    assert plc.requests[0][0] <= store.requests[0][0]  # PLC first: its role lease needs timely renewals


def test_notify_exits_0_within_budget_when_peers_hang(tmp_path, silent, servers):
    store = servers()
    script = render(tmp_path, "app_role.py.j2", plc_role_nodeport=silent, store_nodeport=store.port,
                    keepalived_role_state_file=str(tmp_path / "role"))
    rc, took = run(script, "FAULT")
    assert rc == 0
    assert [r[4] for r in store.requests] == ["FAULT"]  # a hung PLC doesn't stop the store update
    assert took < BUDGET_S + 0.5


def test_sync_resends_recorded_state_or_nothing(tmp_path, servers):
    plc, store = servers(), servers()
    state = tmp_path / "role"
    script = render(tmp_path, "app_role_sync.py.j2", plc_role_nodeport=plc.port, store_nodeport=store.port,
                    keepalived_role_state_file=str(state))
    assert run(script)[0] == 0  # no state recorded yet: nothing sent
    assert plc.requests == [] and store.requests == []
    state.write_text("BACKUP\n")
    assert run(script)[0] == 0
    for srv in (plc, store):
        assert [r[1:] for r in srv.requests] == [
            ("PUT", "/role?source=sync", "application/x-www-form-urlencoded", "BACKUP")]


def test_sync_exits_0_when_nothing_listens(tmp_path):
    state = tmp_path / "role"
    state.write_text("MASTER\n")
    script = render(tmp_path, "app_role_sync.py.j2", plc_role_nodeport=closed_port(), store_nodeport=closed_port(),
                    keepalived_role_state_file=str(state))
    assert run(script)[0] == 0
