import os

os.environ.setdefault("ADMIN_TOKEN", "test-token")


import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


# Install tracing BEFORE the services are imported, with an exporter that
# keeps spans in memory so tests can inspect them. (Both services run in this
# one test process, so they share one tracer provider here.)
from common.telemetry import setup_tracing  # noqa: E402

EXPORTER = InMemorySpanExporter()
PROVIDER = setup_tracing("test", exporter=EXPORTER)


@pytest.fixture
def spans():
    """Call spans() after a request to get every span it produced."""
    PROVIDER.force_flush()   # drop spans left over from earlier tests
    EXPORTER.clear()

    def finished():
        PROVIDER.force_flush()
        return list(EXPORTER.get_finished_spans())

    return finished
