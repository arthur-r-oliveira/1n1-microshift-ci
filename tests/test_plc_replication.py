"""Replication rules of the simulated PLC (apps/opcua-plc/src/plc.py)."""
import time


def sw_entry(seq, value, epoch, origin):
    return {"seq": seq, "id": f"{float(value):.3f}", "value": float(value), "epoch": epoch, "origin": origin,
            "ts": time.time()}


def isl_write(m, value, ts):
    """A local setpoint write on an islands-mode PLC (what WriteSetpoint does)."""
    e = {"origin": m.NODE, "oseq": len(m.by_origin.get(m.NODE, [])) + 1, "id": f"{float(value):.3f}",
         "value": float(value), "ts": ts, "epoch": m.st["epoch"], "vv": m.vv()}
    assert m.i_add(e)
    return e


def sync(a, b):
    """One full anti-entropy exchange, as Replicate does over OPC-UA."""
    b.i_merge({"entries": a.i_missing(b.vv()), "counts": a.counts})
    a.i_merge({"entries": b.i_missing(a.vv()), "counts": b.counts})


# ------------------------------------------------------------ single-writer

def test_single_writer_higher_epoch_wins(plc):
    m = plc()
    for i in range(1, 4):
        assert m.apply_entries([sw_entry(i, 100 + i, 1, "node01")])
    m.apply_entries([sw_entry(3, 999, 2, "node02")])  # same seq, newer epoch
    assert [e["id"] for e in m.journal] == ["101.000", "102.000", "999.000"]
    assert m.st["discarded"][0]["id"] == "103.000"
    assert m.st["setpoint"] == 999.0


def test_single_writer_lower_epoch_ignored_by_active(plc):
    m = plc()
    m.st["role"] = "ACTIVE"
    m.apply_entries([sw_entry(1, 1, 2, "node01")])
    m.apply_entries([sw_entry(1, 7, 1, "node02")], from_active=True)  # both active: neither yields
    assert [e["id"] for e in m.journal] == ["1.000"]
    assert not m.st["discarded"]


def test_single_writer_active_never_yields_to_another_active(plc):
    """Just after a split heals both are ACTIVE; the split-promoted side's higher
    epoch must not overwrite the VIP holder's journal (regression: node01 lost
    its own acknowledged writes when replication beat the VRRP advert)."""
    m = plc("node01")
    m.st["role"] = "ACTIVE"
    m.apply_entries([sw_entry(1, 1, 1, "node01"), sw_entry(2, 1000, 1, "node01")])
    m.apply_entries([sw_entry(2, 2000, 2, "node02")], from_active=True)
    assert [e["id"] for e in m.journal] == ["1.000", "1000.000"]
    assert not m.st["discarded"]


def test_single_writer_standby_defers_to_active_after_split(plc):
    """After a split the side that kept the VIP can hold the lower epoch; the
    standby must still converge to it (regression: journals stayed diverged)."""
    m = plc("node02")
    m.st["role"] = "STANDBY"
    m.apply_entries([sw_entry(1, 1, 1, "node01")])
    m.apply_entries([sw_entry(2, 2000, 2, "node02")])  # island write, promoted to epoch 2
    m.apply_entries([sw_entry(2, 1000, 1, "node01")], from_active=True)
    assert [e["id"] for e in m.journal] == ["1.000", "1000.000"]
    assert [d["id"] for d in m.st["discarded"]] == ["2000.000"]


def test_single_writer_journal_survives_restart(plc, tmp_path):
    m = plc()
    for i in range(1, 6):
        m.apply_entries([sw_entry(i, i, 1, "node01")])
    m.st["counter"] = 42
    m.save_state()
    m2 = plc()
    m2.load()
    assert len(m2.journal) == 5 and m2.st["counter"] == 42


# ------------------------------------------------------------------ islands

def test_islands_union_merge_loses_nothing(plc):
    a, b = plc("node01", "islands"), plc("node02", "islands")
    for i in range(5):  # before the split: node01 writes, node02 mirrors
        isl_write(a, 100 + i, 1000 + i)
        sync(a, b)
    for i in range(10):  # split: both islands write
        isl_write(a, 1000 + i, 2000 + i)
        isl_write(b, 2000 + i, 2000 + i + 0.5)
    sync(a, b)
    ids_a, ids_b = {e["id"] for e in a.journal}, {e["id"] for e in b.journal}
    assert ids_a == ids_b and len(ids_a) == 25
    assert a.vv() == b.vv() == {"node01": 15, "node02": 10}


def test_islands_setpoint_lww_with_conflict_logged(plc):
    a, b = plc("node01", "islands"), plc("node02", "islands")
    isl_write(a, 1, 100.0)
    sync(a, b)
    isl_write(a, 10, 200.0)  # concurrent writes on each island
    isl_write(b, 20, 201.0)
    sync(a, b)
    assert a.st["setpoint"] == b.st["setpoint"] == 20.0  # latest timestamp wins
    assert a.isl["sp_conflict_count"] >= 1 and b.isl["sp_conflict_count"] >= 1
    c = a.isl["sp_conflicts"][-1]
    assert c["winner"]["origin"] == "node02" and c["loser"]["origin"] == "node01"


def test_islands_causal_write_is_not_a_conflict(plc):
    a, b = plc("node01", "islands"), plc("node02", "islands")
    isl_write(a, 1, 100.0)
    sync(a, b)
    isl_write(b, 2, 101.0)  # b saw a's write: an update, not a conflict
    sync(a, b)
    assert a.isl["sp_conflict_count"] == 0 and b.isl["sp_conflict_count"] == 0
    assert a.st["setpoint"] == b.st["setpoint"] == 2.0


def test_islands_lww_tie_breaks_on_origin(plc):
    a, b = plc("node01", "islands"), plc("node02", "islands")
    isl_write(a, 10, 500.0)
    isl_write(b, 20, 500.0)
    sync(a, b)
    assert a.st["setpoint"] == b.st["setpoint"] == 20.0  # same ts: higher origin id


def test_islands_merge_is_idempotent_and_order_independent(plc):
    a, b, c = plc("node01", "islands"), plc("node02", "islands"), plc("node02", "islands", sub="c")
    for i in range(4):
        isl_write(a, 10 + i, 10.0 + i)
    entries = a.i_missing({})
    b.i_merge({"entries": entries})
    assert b.i_merge({"entries": entries}) == 0  # re-delivery adds nothing
    c.i_merge({"entries": list(reversed(entries))})  # out of order: gaps wait for a resend
    c.i_merge({"entries": entries})
    assert b.vv() == c.vv() and b.st["setpoint"] == c.st["setpoint"] == 13.0


def test_islands_g_counter_sums_both_islands(plc):
    a, b = plc("node01", "islands"), plc("node02", "islands")
    a.counts.update(node01=300)  # increments made on each island
    b.counts.update(node01=120, node02=180)  # b mirrored 120 of a's before the split
    sync(a, b)
    assert a.st["counter"] == b.st["counter"] == 480
    assert a.counts == b.counts == {"node01": 300, "node02": 180}


def test_islands_state_survives_restart(plc):
    a = plc("node01", "islands")
    isl_write(a, 5, 100.0)
    a.i_merge({"entries": [{"origin": "node02", "oseq": 1, "id": "7.000", "value": 7.0, "ts": 200.0,
                            "epoch": 1, "vv": {}}], "counts": {"node02": 50}})
    a.counts["node01"] = 25
    a.save_state()
    a2 = plc("node01", "islands")
    a2.load()
    assert a2.vv() == {"node01": 1, "node02": 1}
    assert a2.st["setpoint"] == 7.0 and a2.st["counter"] == 75


def test_mode_switch_ignores_the_other_modes_journal(plc):
    """A PVC written in islands mode must not crash a single-writer PLC (and vice versa)."""
    a = plc("node01", "islands")
    isl_write(a, 5, 100.0)
    a.save_state()
    sw = plc("node01", "single-writer")
    sw.load()
    assert sw.journal == []
    for i in range(1, 3):
        sw.apply_entries([sw_entry(i, i, 1, "node01")])
    isl = plc("node01", "islands")
    isl.load()
    assert isl.vv() == {"node01": 1}


def test_lww_same_millisecond_same_origin(plc):
    """Two setpoints from one node in the same millisecond: the later one
    (higher oseq) wins. Before FAILURES.md #33 they tied and the earlier
    value stuck, which made test_split_local flaky."""
    m = plc("islands", "node02")
    first = {"ts": 1.000, "origin": "node02", "oseq": 3}
    second = {"ts": 1.000, "origin": "node02", "oseq": 4}
    assert m.lww_newer(second, first) and not m.lww_newer(first, second)
