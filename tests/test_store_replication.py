"""Replication rules of the replicated store (apps/replicated-store/src/server.py)."""


def rec(seq, rid, epoch, origin="node01"):
    return {"seq": seq, "id": rid, "epoch": epoch, "origin": origin, "ts": float(seq), "value": seq}


def isl_rec(m, rid, ts):
    r = {"origin": m.NODE, "oseq": len(m.by_origin.get(m.NODE, [])) + 1, "id": rid, "epoch": 1, "ts": ts,
         "value": 0}
    with m.lock:
        assert m.i_add(r)


def test_apply_in_order_and_gap(store):
    m = store()
    assert m.apply([rec(1, "a", 1), rec(2, "b", 1)]) is None
    assert m.apply([rec(4, "d", 1)]) == 2  # gap: ask for a resend from seq 2
    assert [r["id"] for r in m.records] == ["a", "b"]


def test_standby_defers_to_active_after_split(store):
    m = store("node02")
    m.apply([rec(1, "a", 1)])
    m.append(rec(2, "island-b", 2, "node02"))  # written while both were active
    m.apply([rec(2, "island-a", 1), rec(3, "next-a", 1)], from_active=True)
    assert [r["id"] for r in m.records] == ["a", "island-a", "next-a"]
    assert list(m.discarded) == ["island-b"]


def test_active_never_yields_to_another_active(store):
    # Moments after a split heals both are ACTIVE; the split-promoted side has
    # the higher epoch but must not overwrite the VIP holder's history.
    m = store("node01")
    m.state["role"] = "ACTIVE"
    m.apply([rec(1, "a", 1)])
    m.append(rec(2, "island-a", 1))
    m.apply([rec(2, "island-b", 2, "node02")], from_active=True)
    assert [r["id"] for r in m.records] == ["a", "island-a"] and not m.discarded


def test_discards_count_own_writes_once(store):
    # A standby that drops its tail, adopts the other side's, then has to drop
    # that too reports only its own writes, and an own write adopted back is
    # not lost.
    m = store("node02")
    m.apply([rec(1, "a", 1)])
    m.append(rec(2, "mine", 2, "node02"))
    m.apply([rec(2, "theirs", 1)], from_active=True)
    assert list(m.discarded) == ["mine"]
    m.apply([rec(2, "mine", 2, "node02")], from_active=True)
    assert [r["id"] for r in m.records] == ["a", "mine"] and not m.discarded


def test_active_keeps_its_log_against_lower_epoch(store):
    m = store()
    m.state["role"] = "ACTIVE"
    m.apply([rec(1, "a", 2)])
    m.apply([rec(1, "x", 1, "node02")], from_active=True)
    assert [r["id"] for r in m.records] == ["a"] and not m.discarded


def test_islands_union_and_identical_order(store):
    a, b = store("node01", "islands"), store("node02", "islands")
    for i in range(10):
        isl_rec(a, f"a{i}", 100 + i)
        isl_rec(b, f"b{i}", 100 + i + 0.5)
    b.i_merge(a.i_missing(b.vv()))
    a.i_merge(b.i_missing(a.vv()))
    ids = lambda m: [r["id"] for r in m.i_sorted()]  # noqa: E731
    assert ids(a) == ids(b) and len(ids(a)) == 20
    assert [r["seq"] for r in a.i_sorted()] == list(range(1, 21))


def test_islands_log_survives_restart(store):
    a = store("node01", "islands")
    for i in range(3):
        isl_rec(a, f"a{i}", i)
    a.i_merge([{"origin": "node02", "oseq": 1, "id": "b0", "epoch": 1, "ts": 9.0, "value": 0}])
    a2 = store("node01", "islands")
    a2.load()
    assert a2.vv() == {"node01": 3, "node02": 1}


def test_mode_switch_ignores_the_other_modes_records(store):
    a = store("node01", "islands")
    isl_rec(a, "i0", 1.0)
    sw = store("node01", "single-writer")
    sw.load()
    sw.apply([rec(1, "s1", 1)])
    sw2 = store("node01", "single-writer")
    sw2.load()
    assert [r["id"] for r in sw2.records] == ["s1"]
    isl = store("node01", "islands")
    isl.load()
    assert isl.vv() == {"node01": 1}
