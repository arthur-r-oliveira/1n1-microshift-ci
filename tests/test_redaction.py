"""Public output: run_tests.py redacts lab identifiers, publish.py refuses leaks."""
import json

import pytest

import publish
import run_tests

LAB = {"NODE0_HOST": "edge-a.plant.example.net", "NODE1_HOST": "edge-b.plant.example.net",
       "VIP_ADDRESS": "192.168.50.10"}


@pytest.mark.parametrize("text", [
    "VIP held by 192.168.50.10",
    "peer 10.1.2.3 unreachable",
    "src 172.20.0.5",
    "link/ether 00:50:56:ab:cd:ef",
    "ssh root@edge-a.plant.example.net",
    "hostname edge-b",
    "search plant.example.net",
])
def test_leaks_found(text):
    assert publish.leaks(text, LAB)


@pytest.mark.parametrize("text", [
    "VIP held by <vip1>, node01 MASTER",
    "public 1.1.1.1 and 8.8.8.8",
    "https://access.redhat.com/solutions/7127121",
    "keepalived-2.2.8-6.el9 from rhel-9-for-x86_64-appstream-rpms",
    "time 172.5s, ratio 10.5",
])
def test_clean_text_passes(text):
    assert publish.leaks(text, LAB) == []


def test_hosts_named_like_the_labels_are_not_leaks():
    assert publish.leaks("node01 and node02", {"NODE0_HOST": "node01", "NODE1_HOST": "node02"}) == []


def test_redactor_output_passes_the_publish_check():
    r = run_tests.Redactor()
    r.add(LAB["NODE0_HOST"], "node01")
    r.add("edge-a", "node01")
    r.add("plant.example.net", "<domain>")
    r.add(LAB["VIP_ADDRESS"], "<vip1>")
    raw = ("edge-a.plant.example.net (edge-a) holds 192.168.50.10, gw 192.168.50.1, "
           "mac 00:50:56:ab:cd:ef, dns plant.example.net")
    out = r(raw)
    assert publish.leaks(out, {"NODE0_HOST": LAB["NODE0_HOST"], "VIP_ADDRESS": LAB["VIP_ADDRESS"]}) == []
    assert "node01" in out and "<vip1>" in out and "<ip>" in out and "<mac>" in out


def test_publish_refuses_leaky_results(tmp_path, monkeypatch):
    for k, v in LAB.items():
        monkeypatch.setenv(k, v)
    res = tmp_path / "results.json"
    res.write_text(json.dumps({"run_id": 1, "note": "served by edge-a.plant.example.net"}))
    with pytest.raises(SystemExit) as e:
        publish.main(res, tmp_path / "site")
    assert "refusing to publish" in str(e.value) and "edge-a" not in str(e.value)
    assert not (tmp_path / "site" / "data" / "runs" / "1.json").exists()
