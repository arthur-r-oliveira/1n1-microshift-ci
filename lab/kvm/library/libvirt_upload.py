#!/usr/bin/python
# -*- coding: utf-8 -*-
# Upload a local file into a libvirt storage pool as a new volume.
#
# community.libvirt.virt_volume creates volumes from XML (empty, cloned or
# as a qcow2 overlay) but can't fill one from a file on the controller. This
# module does only that, through a libvirt stream, so a user in the libvirt
# group can fill a root-owned pool without sudo (what 'virsh vol-upload' did).
from __future__ import annotations

DOCUMENTATION = r"""
---
module: libvirt_upload
short_description: Upload a local file into a libvirt storage pool as a new volume
description:
  - Creates volume O(name) in pool O(pool) with the size of O(src) and streams the file into it.
  - Idempotent by name. An existing volume is left as it is, whatever its content.
options:
  uri:
    description: libvirt connection URI.
    type: str
    default: qemu:///system
  pool:
    description: Name of an active storage pool.
    type: str
    required: true
  name:
    description: Name of the volume to create.
    type: str
    required: true
  src:
    description: Path of the file to upload, on the host the module runs on.
    type: path
    required: true
  format:
    description: Format of the file (C(qcow2), C(raw), C(iso)), recorded in the volume.
    type: str
    default: raw
requirements:
  - libvirt-python
"""

EXAMPLES = r"""
- name: Upload the RHEL guest image
  libvirt_upload:
    pool: ushift
    name: rhel-9.8-base.qcow2
    src: ~/Downloads/rhel-9.8-x86_64-kvm.qcow2
    format: qcow2
"""

RETURN = r"""
path:
  description: Path of the volume on the libvirt host.
  returned: success, except in check mode when the volume doesn't exist yet
  type: str
size:
  description: Bytes uploaded (0 when the volume already existed).
  returned: success
  type: int
"""

import os
from xml.sax.saxutils import escape

from ansible.module_utils.basic import AnsibleModule

try:
    import libvirt
except ImportError:
    libvirt = None

CHUNK = 4 * 1024 * 1024


def volume_xml(name, size, fmt):
    return (f"<volume><name>{escape(name)}</name><allocation>0</allocation>"
            f"<capacity unit='bytes'>{int(size)}</capacity>"
            f"<target><format type='{escape(fmt)}'/></target></volume>")


def find_volume(pool, name):
    try:
        return pool.storageVolLookupByName(name)
    except libvirt.libvirtError as e:
        if e.get_error_code() == libvirt.VIR_ERR_NO_STORAGE_VOL:
            return None
        raise


def upload(conn, pool, name, src, fmt, check_mode=False):
    """Returns (changed, path, bytes uploaded)."""
    vol = find_volume(pool, name)
    if vol is not None:
        return False, vol.path(), 0
    size = os.path.getsize(src)
    if check_mode:
        return True, None, size
    vol = pool.createXML(volume_xml(name, size, fmt), 0)
    stream = conn.newStream(0)
    try:
        vol.upload(stream, 0, size, 0)
        with open(src, "rb") as f:
            while True:
                data = f.read(CHUNK)
                if not data:
                    break
                sent = 0
                while sent < len(data):
                    sent += stream.send(data[sent:])
        stream.finish()
    except BaseException:
        # A half-written volume would pass the next run's idempotency check.
        try:
            stream.abort()
        finally:
            vol.delete(0)
        raise
    return True, vol.path(), size


def main():
    module = AnsibleModule(
        argument_spec=dict(
            uri=dict(type="str", default="qemu:///system"),
            pool=dict(type="str", required=True),
            name=dict(type="str", required=True),
            src=dict(type="path", required=True),
            format=dict(type="str", default="raw"),
        ),
        supports_check_mode=True,
    )
    if libvirt is None:
        module.fail_json(msg="the libvirt Python bindings are required (dnf install python3-libvirt)")
    p = module.params
    if not os.path.isfile(p["src"]):
        module.fail_json(msg=f"src not found: {p['src']}")
    try:
        conn = libvirt.open(p["uri"])
        pool = conn.storagePoolLookupByName(p["pool"])
        changed, path, size = upload(conn, pool, p["name"], p["src"], p["format"], module.check_mode)
    except libvirt.libvirtError as e:
        module.fail_json(msg=str(e))
    module.exit_json(changed=changed, path=path, size=size)


if __name__ == "__main__":
    main()
