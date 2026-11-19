"""tools/offline_dashboard.py: one self-contained HTML file from the gh-pages site."""
import base64
import datetime
import gzip
import json
import re

import pytest

import offline_dashboard

INDEX = {"runs": [{"run_id": str(i)} for i in range(1, 6)]}
SITE = {
    "index.html": b'<html><head><link rel="stylesheet" href="style.css"></head>'
                  b'<body><script src="app.js"></script></body></html>',
    "style.css": b"body { color: red; }",
    "app.js": b"init();",
    "data/index.json": json.dumps(INDEX).encode(),
    "data/findings.json": b'{"findings": []}',
    **{f"data/runs/{r['run_id']}.json": json.dumps({"run_id": r["run_id"]}).encode() for r in INDEX["runs"]},
}
NOW = datetime.datetime(2026, 10, 27, 12, 0, tzinfo=datetime.timezone.utc)


def embedded(html):
    data = json.loads(re.search(r"const OFFLINE = (\{.*?\});", html).group(1))
    return {k: gzip.decompress(base64.b64decode(v)) for k, v in data.items()}


def test_inlines_assets_and_keeps_latest_runs():
    html, meta = offline_dashboard.build(SITE.__getitem__, "abc1234", keep_runs=2, extra_runs=["1"], now=NOW)
    assert 'href="style.css"' not in html and 'src="app.js"' not in html
    assert "body { color: red; }" in html and "init();" in html
    files = embedded(html)
    assert files["data/index.json"] == SITE["data/index.json"]
    assert sorted(k for k in files if k.startswith("data/runs/")) == [
        "data/runs/1.json", "data/runs/4.json", "data/runs/5.json"]
    assert meta == {"built": "2026-10-27 12:00 UTC", "built_ms": int(NOW.timestamp() * 1000), "ref": "abc1234",
                    "total": 5, "detailed": 3}


def test_all_runs():
    html, meta = offline_dashboard.build(SITE.__getitem__, "abc1234", keep_runs=0, now=NOW)
    assert meta["detailed"] == 5 and len(embedded(html)) == 7


def test_unknown_run_rejected():
    with pytest.raises(SystemExit, match="not in the index"):
        offline_dashboard.build(SITE.__getitem__, "abc1234", extra_runs=["99"])


def test_refuses_leaks():
    site = {**SITE, "data/runs/5.json": b'{"vip": "192.168.50.10"}'}
    with pytest.raises(SystemExit, match="lab identifier"):
        offline_dashboard.build(site.__getitem__, "abc1234")


def test_index_html_shape_checked():
    site = {**SITE, "index.html": b"<html></html>"}
    with pytest.raises(SystemExit, match="changed shape"):
        offline_dashboard.build(site.__getitem__, "abc1234")


def test_reads_a_local_site_directory(tmp_path):
    """--site: the KVM lab publishes to a local directory, not gh-pages."""
    site = tmp_path / "site-kvm"
    for path, data in {k: v for k, v in SITE.items() if k != "data/findings.json"}.items():
        (site / path).parent.mkdir(parents=True, exist_ok=True)
        (site / path).write_bytes(data)
    out = tmp_path / "out.html"
    offline_dashboard.main(["--site", str(site), "--runs", "2", "-o", str(out)])
    files = embedded(out.read_text())
    assert set(files) == {"data/index.json", "data/runs/4.json", "data/runs/5.json"}
    assert '"ref": "local site-kvm"' in out.read_text()
