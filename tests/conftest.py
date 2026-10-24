"""Shared helpers: load the app modules as fresh, isolated instances.

The PLC and the store keep their state in module globals and read their
settings (mode, node name, data dir) from the environment at import time, so
each test gets its own copy of the module with its own data directory.
"""
import importlib.util
import itertools
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))
_n = itertools.count()


def load_app(path, data_dir, node, mode, **env):
    old = dict(os.environ)
    os.environ.update(REPLICATION_MODE=mode, NODE_NAME=node, DATA_DIR=str(data_dir), PEER_OPCUA="", PEER_URL="",
                      **env)
    try:
        spec = importlib.util.spec_from_file_location(f"app_{next(_n)}", REPO / path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        os.environ.clear()
        os.environ.update(old)
    os.makedirs(data_dir, exist_ok=True)
    return mod


@pytest.fixture
def plc(tmp_path):
    """plc(node, mode) -> a fresh PLC module instance."""
    def make(node="node01", mode="single-writer", sub=None):
        return load_app("apps/opcua-plc/src/plc.py", tmp_path / (sub or node), node, mode)
    return make


@pytest.fixture
def store(tmp_path):
    """store(node, mode) -> a fresh replicated-store module instance."""
    def make(node="node01", mode="single-writer", sub=None):
        return load_app("apps/replicated-store/src/server.py", tmp_path / (sub or node), node, mode)
    return make
