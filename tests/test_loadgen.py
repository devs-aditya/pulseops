from tools.loadgen.loadgen import Results, percentile


def test_percentile_nearest_rank():
    data = list(range(1, 101))          # 1..100
    assert percentile(data, 50) == 50
    assert percentile(data, 95) == 95
    assert percentile(data, 100) == 100
    assert percentile([7], 95) == 7


def test_results_count_errors_but_time_only_successes():
    r = Results()
    r.add(200, 50); r.add(200, 70); r.add(504, 2000)
    assert r.total == 3 and r.errors == 1
    assert r.latencies_ms == [50, 70]   # a 504 doesn't pollute the latency numbers
