"""Shared telemetry: OpenTelemetry tracing + JSON logs with trace IDs.

Each service only needs:

    logger = configure_logging("checkout")
    app = FastAPI(...)
    setup_tracing("checkout", app)
"""
from common.telemetry.logs import JsonFormatter, configure_logging
from common.telemetry.tracing import current_ids, get_tracer, setup_tracing

__all__ = ["JsonFormatter", "configure_logging", "current_ids", "get_tracer", "setup_tracing"]
