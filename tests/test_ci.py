"""tools/ci.py: the workflow step logic that used to be inline shell."""
import datetime
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import ci  # noqa: E402

LISBON = ZoneInfo("Europe/Lisbon")


def test_gate_passes_every_non_scheduled_event():
    for event in ("push", "workflow_dispatch", "pull_request"):
        assert ci.gate_decision(event, "")


def test_gate_keeps_the_cron_entry_for_todays_lisbon_offset():
    summer = datetime.datetime(2026, 7, 6, 15, 40, tzinfo=LISBON)   # UTC+1
    winter = datetime.datetime(2026, 12, 7, 16, 40, tzinfo=LISBON)  # UTC+0
    assert ci.gate_decision("schedule", "30 15 * * 1", summer)
    assert not ci.gate_decision("schedule", "30 16 * * 1", summer)
    assert ci.gate_decision("schedule", "30 16 * * 1", winter)
    assert not ci.gate_decision("schedule", "30 15 * * 1", winter)


def test_replication_mode_follows_run_number_parity_unless_chosen():
    assert ci.replication_mode("auto", "37") == "single-writer"
    assert ci.replication_mode("auto", "38") == "islands"
    assert ci.replication_mode("", "5") == "single-writer"
    assert ci.replication_mode("islands", "37") == "islands"


def test_mask_covers_name_domain_and_addresses():
    fake = {"node01.lab.example": {"192.0.2.11"}, "ushift-node02": {"192.0.2.12"}}
    values = ci.mask_values(["node01.lab.example", "", "ushift-node02"], resolver=lambda h: fake[h])
    assert values == sorted({"node01", "lab.example", "192.0.2.11", "ushift-node02", "192.0.2.12"})


def test_mask_prints_only_mask_commands(monkeypatch, capsys):
    monkeypatch.setenv("NODE0_HOST", "node01.lab.example")
    for k in ("NODE1_HOST", "CLIENT_A_HOST", "CLIENT_B_HOST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(ci, "resolve", lambda h: {"192.0.2.11"})
    ci.cmd_mask()
    lines = capsys.readouterr().out.splitlines()
    assert lines and all(line.startswith("::add-mask::") for line in lines)


def test_keep_then_restore_results(tmp_path):
    results = tmp_path / "results/results.json"
    results.parent.mkdir()
    results.write_text('{"ok": true}')
    home = tmp_path / "kept"
    ci.keep_results(results, home, "123")
    assert (home / "123/results.json").read_text() == '{"ok": true}'

    results.unlink()
    assert ci.restore_results(results, home, "123")
    assert results.read_text() == '{"ok": true}'
    assert not ci.restore_results(results, home, "123")  # present: left alone


def test_keep_prunes_copies_older_than_a_week(tmp_path):
    home = tmp_path / "kept"
    old, recent = home / "1", home / "2"
    old.mkdir(parents=True)
    recent.mkdir()
    week_ago = time.time() - (ci.KEEP_DAYS + 1) * 86400
    os.utime(old, (week_ago, week_ago))
    ci.keep_results(tmp_path / "missing.json", home, "3")
    assert not old.exists() and recent.exists() and not (home / "3").exists()


def test_stopped_stage():
    assert ci.stopped_stage("failure", "skipped") == "lint"
    assert ci.stopped_stage("success", "failure") == "deploy"
    assert ci.stopped_stage("success", "success") == "test"


def test_copy_site_skips_git_and_unwritable(tmp_path):
    site = tmp_path / "site"
    (site / ".git").mkdir(parents=True)
    (site / "data").mkdir()
    (site / "index.html").write_text("x")
    (site / "data/index.json").write_text("[]")
    dest = tmp_path / "www"
    assert not ci.copy_site(site, dest)  # missing
    dest.mkdir()
    assert ci.copy_site(site, dest)
    assert (dest / "index.html").exists() and (dest / "data/index.json").exists() and not (dest / ".git").exists()


def test_every_workflow_step_command_exists():
    wf = (Path(__file__).resolve().parents[1] / ".github/workflows/validate.yml").read_text()
    used = {line.split("tools/ci.py", 1)[1].split()[0] for line in wf.splitlines() if "tools/ci.py " in line}
    assert used and used <= set(ci.COMMANDS), used - set(ci.COMMANDS)
