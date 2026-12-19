"""publish.py: runs that stopped early, test-definition versions, badge files."""
import datetime
import json

import publish

NOW = datetime.datetime(2026, 10, 26, 18, 0, tzinfo=datetime.timezone.utc)
VERSIONS = [{"version": 2, "since": "bbbbbbb"}, {"version": 1, "since": None}]


def test_stub_for_a_run_that_stopped_in_deploy(tmp_path, monkeypatch):
    env = {"GITHUB_RUN_ID": "42", "GITHUB_RUN_NUMBER": "7", "GITHUB_SHA": "abc", "GITHUB_SERVER_URL": "https://x",
           "GITHUB_REPOSITORY": "o/r", "GITHUB_REF_NAME": "main", "REPLICATION_MODE": "single-writer"}
    r = publish.stub("deploy", env)
    assert r["verdict"] == "error" and r["failed_stage"] == "deploy" and r["tests"] == []
    assert r["run_url"] == "https://x/o/r/actions/runs/42" and r["replication_mode"] == "single-writer"
    monkeypatch.setattr(publish, "tests_version", lambda sha, versions=None: 2)
    s = publish.summary(r)  # must not need tests or an environment
    assert s["verdict"] == "error" and s["counts"] == {} and s["tests"] == {} and s["microshift"] is None
    assert s["failed_stage"] == "deploy" and s["tests_version"] == 2


def test_tests_version_follows_ancestry(monkeypatch):
    anc = {("bbbbbbb", "new"): True, ("bbbbbbb", "old"): False, ("bbbbbbb", "foreign"): None}
    monkeypatch.setattr(publish, "_is_ancestor", lambda c, sha: anc[(c, sha)])
    assert publish.tests_version("new", VERSIONS) == 2
    assert publish.tests_version("old", VERSIONS) == 1
    assert publish.tests_version("foreign", VERSIONS) is None  # unknown commit: don't guess
    assert publish.tests_version(None, VERSIONS) is None


def _run(n, verdict, hours_ago, version=2, t05=None):
    r = {"run_id": str(n), "run_number": str(n), "verdict": verdict, "tests_version": version,
         "started": (NOW - datetime.timedelta(hours=hours_ago)).isoformat(), "tests": {}}
    if t05 is not None:
        r["tests"]["T05"] = {"s": "pass", "v": t05}
    return r


def test_badges_count_errors_and_only_current_definitions():
    idx = {"runs": [_run(1, "fail", 30, version=1),           # old definitions: ignored
                    _run(2, "pass", 20, t05=2.0), _run(3, "error", 10), _run(4, "pass", 5, t05=1.8),
                    _run(5, "pass", 24 * 9, t05=9.9)]}         # outside 7 days: ignored
    idx["runs"].sort(key=lambda x: x["started"])
    b = publish.badges(idx, NOW)
    assert b["pass-rate"]["message"] == "67% of 3 runs" and b["pass-rate"]["color"] == "red"
    assert b["last-run"]["message"] == "pass #4" and b["last-run"]["color"] == "brightgreen"
    assert b["failover"]["message"] == "2.0 s to Node 02"
    assert all(x["schemaVersion"] == 1 for x in b.values())
    json.dumps(b)


def test_badges_with_no_runs():
    b = publish.badges({"runs": []}, NOW)
    assert b["pass-rate"]["message"] == "no runs" and b["last-run"]["message"] == "none"



def _publish(tmp_path, monkeypatch, results):
    for k in publish.LAB_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(publish, "tests_version", lambda sha, versions=None: 2)
    res = tmp_path / "results.json"
    res.write_text(json.dumps(results))
    publish.main(res, tmp_path / "site")
    return json.loads((tmp_path / "site" / "data" / "index.json").read_text())


def test_early_stops_are_counted_not_published(tmp_path, monkeypatch):
    runs = tmp_path / "site" / "data" / "runs"
    runs.mkdir(parents=True)
    old = [{"run_id": "1", "verdict": "error", "failed_stage": "deploy", "started": "2026-11-01T00:00:00+00:00"},
           {"run_id": "2", "verdict": "pass", "started": "2026-11-02T00:00:00+00:00", "run_url": "https://x/2"},
           {"run_id": "3", "verdict": "error", "failed_stage": "lint", "started": "2026-11-03T00:00:00+00:00"}]
    for x in old:
        (runs / f"{x['run_id']}.json").write_text("{}")
    (tmp_path / "site" / "data" / "index.json").write_text(json.dumps({"runs": old}))

    stopped = publish.stub("deploy", {"GITHUB_RUN_ID": "4", "GITHUB_SERVER_URL": "https://x", "GITHUB_REPOSITORY": "o/r"})
    idx = _publish(tmp_path, monkeypatch, stopped)
    assert [x["run_id"] for x in idx["runs"]] == ["2"]  # old early stops purged, the new one not added
    assert idx["early_stops"]["by_stage"] == {"deploy": 2, "lint": 1}
    assert idx["early_stops"]["last"] == stopped["started"]
    assert sorted(f.name for f in runs.iterdir()) == ["2.json"]
    assert idx["run_logs_since"] == publish.RUN_LOGS_SINCE
    datetime.datetime.fromisoformat(idx["run_logs_since"])  # the dashboard compares it with Date.parse

    ran = {"run_id": "5", "verdict": "pass", "started": "2026-12-20T00:00:00+00:00", "tests": [{"id": "T01", "title": "t", "status": "pass"}]}
    idx = _publish(tmp_path, monkeypatch, ran)
    assert [x["run_id"] for x in idx["runs"]] == ["2", "5"] and (runs / "5.json").exists()
    assert idx["early_stops"]["by_stage"] == {"deploy": 2, "lint": 1}  # purge is idempotent
