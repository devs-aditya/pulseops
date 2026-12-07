from common.telemetry import new_span_id, new_trace_id, parse_traceparent


def test_ids_have_w3c_lengths():
    assert len(new_trace_id()) == 32
    assert len(new_span_id()) == 16


def test_parse_valid_traceparent():
    tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    assert parse_traceparent(tp) == ("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7")


def test_parse_rejects_garbage():
    assert parse_traceparent(None) is None
    assert parse_traceparent("not-a-header") is None
