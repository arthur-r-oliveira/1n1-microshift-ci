"""Application metrics: series and summaries (tools/app_metrics.py, tools/publish.py)."""
import app_metrics
import publish


def test_stats_percentiles():
    s = app_metrics.stats([1, 2, 3, 4, 100, None, "x"])
    assert s["n"] == 5 and s["p50"] == 3 and s["max"] == 100
    assert app_metrics.stats([]) is None


def test_summarize_series_rates_and_gaps():
    rows = [
        (100.0, "node01", "store", {"role": "ACTIVE", "lag": 2, "writes": 10, "repl_rtt_ms": 1.5, "peer_sync_age_s": 0.2}),
        (102.0, "node01", "store", {"role": "ACTIVE", "lag": 0, "writes": 50, "repl_rtt_ms": 2.5, "peer_sync_age_s": 0.4}),
        (104.0, "node01", "store", None),  # unreachable: a gap, not zeros
        (100.0, "node02", "plc", {"role": "STANDBY", "last_seq": 7, "peer_acked_seq": 7, "writes": 0}),
    ]
    a = app_metrics.summarize(rows, 100.0, {"store_write": [3.0, 4.0, 5.0]})
    s = a["series"]["node01/store"]
    assert s["t"] == [0.0, 2.0, 4.0]
    assert s["writes_per_s"] == [None, 20.0, None]
    assert s["lag"] == [2, 0, None] and s["active"] == [1, 1, None]
    assert a["series"]["node02/plc"]["active"] == [0] and a["series"]["node02/plc"]["lag"] == [0]
    assert a["server"]["node01/store"]["repl_rtt_ms"]["max"] == 2.5
    assert a["final"]["node01/store"]["writes"] == 50
    assert a["client"]["store_write"]["p50"] == 4.0


def test_publish_app_summary():
    r = {"app_metrics": {"client": {"store_write": {"p95": 12.0}, "plc_write": {"p95": 30.0}},
                         "server": {"node01/store": {"lag": {"max": 3}, "repl_rtt_ms": {"p95": 2.0}},
                                    "node01/plc": {"lag": {"max": 1}}}}}
    assert publish.app_summary(r) == {"store_write_p95_ms": 12.0, "plc_write_p95_ms": 30.0, "store_lag_max": 3,
                                      "store_repl_rtt_p95_ms": 2.0, "plc_lag_max": 1}
    assert publish.app_summary({}) == {}
