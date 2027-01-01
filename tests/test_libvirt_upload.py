"""lab/kvm/library/libvirt_upload.py against a fake libvirt connection: the
volume XML, idempotency by name, the streamed bytes, and cleanup on failure."""
import importlib.util
import sys
import types
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
NO_VOL = 50  # libvirt.VIR_ERR_NO_STORAGE_VOL


class LibvirtError(Exception):
    def __init__(self, code):
        super().__init__(f"libvirt error {code}")
        self.code = code

    def get_error_code(self):
        return self.code


fake = types.ModuleType("libvirt")
fake.libvirtError = LibvirtError
fake.VIR_ERR_NO_STORAGE_VOL = NO_VOL


@pytest.fixture(scope="module")
def mod():
    sys.modules["libvirt"] = fake
    try:
        spec = importlib.util.spec_from_file_location("libvirt_upload", REPO / "lab/kvm/library/libvirt_upload.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        yield m
    finally:
        del sys.modules["libvirt"]


class Stream:
    def __init__(self, fail_after=None):
        self.data, self.finished, self.aborted, self.fail_after = b"", False, False, fail_after

    def send(self, chunk):
        if self.fail_after is not None and len(self.data) >= self.fail_after:
            raise LibvirtError(1)
        part = chunk[:1000]  # short writes: the module must loop
        self.data += part
        return len(part)

    def finish(self):
        self.finished = True

    def abort(self):
        self.aborted = True


class Vol:
    def __init__(self, pool, name, xml):
        self.pool, self.name, self.xml, self.stream = pool, name, xml, None

    def path(self):
        return f"/pool/{self.name}"

    def upload(self, stream, offset, length, flags):
        self.stream, self.length = stream, length

    def delete(self, flags):
        del self.pool.vols[self.name]


class Pool:
    def __init__(self):
        self.vols = {}

    def storageVolLookupByName(self, name):
        if name not in self.vols:
            raise LibvirtError(NO_VOL)
        return self.vols[name]

    def createXML(self, xml, flags):
        name = ET.fromstring(xml).findtext("name")
        self.vols[name] = Vol(self, name, xml)
        return self.vols[name]


class Conn:
    def __init__(self, stream):
        self.stream = stream

    def newStream(self, flags):
        return self.stream


def test_volume_xml(mod):
    x = ET.fromstring(mod.volume_xml("a&b.qcow2", 12345, "qcow2"))
    assert x.findtext("name") == "a&b.qcow2"
    assert x.find("capacity").get("unit") == "bytes" and x.findtext("capacity") == "12345"
    assert x.find("target/format").get("type") == "qcow2"


def test_uploads_all_bytes_then_is_idempotent(mod, tmp_path):
    src = tmp_path / "img"
    payload = bytes(range(256)) * 50
    src.write_bytes(payload)
    pool, stream = Pool(), Stream()
    changed, path, size = mod.upload(Conn(stream), pool, "base.qcow2", str(src), "qcow2")
    assert (changed, path, size) == (True, "/pool/base.qcow2", len(payload))
    assert stream.data == payload and stream.finished
    assert pool.vols["base.qcow2"].length == len(payload)

    again = mod.upload(Conn(Stream()), pool, "base.qcow2", str(src), "qcow2")
    assert again == (False, "/pool/base.qcow2", 0)


def test_check_mode_creates_nothing(mod, tmp_path):
    src = tmp_path / "img"
    src.write_bytes(b"x" * 10)
    pool = Pool()
    assert mod.upload(Conn(Stream()), pool, "v", str(src), "raw", check_mode=True) == (True, None, 10)
    assert pool.vols == {}


def test_failed_upload_removes_the_volume(mod, tmp_path):
    src = tmp_path / "img"
    src.write_bytes(b"y" * 5000)
    pool, stream = Pool(), Stream(fail_after=2000)
    with pytest.raises(LibvirtError):
        mod.upload(Conn(stream), pool, "v", str(src), "raw")
    assert stream.aborted and "v" not in pool.vols
