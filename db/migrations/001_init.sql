-- Day 5: the first version of the PulseOps database.
--
-- A table is a sheet with fixed columns. Each row is one record. The PRIMARY
-- KEY is the column that must be different on every row: PostgreSQL refuses a
-- second row with the same key. That refusal is what makes replays harmless.
--
-- Never edit this file after it has run somewhere. To change the database,
-- add 002_..., 003_... and so on (see migrate() in processor/store.py).

-- One row per span: one step of one order ---------------------------------
CREATE TABLE spans (
    span_id        text PRIMARY KEY,            -- the same span can never be saved twice
    trace_id       text NOT NULL,               -- the order's tracking number
    parent_span_id text,                        -- empty (NULL) = first step of the trace
    service        text NOT NULL,
    operation      text NOT NULL,
    kind           text NOT NULL,
    start_ts       timestamptz NOT NULL,        -- timestamptz = a moment in time, kept in UTC
    duration_ms    double precision NOT NULL CHECK (duration_ms >= 0),
    status         text NOT NULL,
    http_status    integer,
    scenario_id    text,
    attributes     jsonb NOT NULL DEFAULT '{}'  -- extra facts whose names vary per service
);
-- An index is like the index at the back of a book: jump to the page instead
-- of reading every page. Each one makes reads faster and writes a bit slower,
-- so we only add the two we know we need.
CREATE INDEX spans_trace_id   ON spans (trace_id);           -- "show me this order"
CREATE INDEX spans_service_ts ON spans (service, start_ts);  -- "Payment, last 10 seconds" (Day 6)

-- One row per log line ------------------------------------------------------
CREATE TABLE logs (
    stream_id   text PRIMARY KEY,   -- a log has no ID of its own, so we use its Redis message ID
    ts          timestamptz NOT NULL,
    service     text NOT NULL,
    severity    text NOT NULL,
    message     text NOT NULL,
    trace_id    text,
    span_id     text,
    scenario_id text
);
CREATE INDEX logs_trace_id ON logs (trace_id);

-- The tables below stay empty today ----------------------------------------

-- Day 6: one row per service + route + 10-second window.
CREATE TABLE windows (
    service      text NOT NULL,
    route        text NOT NULL,
    window_start timestamptz NOT NULL,
    count        integer NOT NULL CHECK (count >= 0),
    error_count  integer NOT NULL CHECK (error_count >= 0),
    p50_ms       double precision,
    p95_ms       double precision,
    PRIMARY KEY (service, route, window_start)   -- the three together must be unique
);

-- Day 8: one row per incident.
CREATE TABLE incidents (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    service      text NOT NULL,
    signal       text NOT NULL CHECK (signal IN ('latency', 'errors')),
    state        text NOT NULL CHECK (state IN ('open', 'recovering', 'resolved')),
    trigger_rule jsonb NOT NULL,
    first_seen   timestamptz NOT NULL,
    last_seen    timestamptz NOT NULL,
    recovered_at timestamptz,
    likely_cause jsonb
);

-- The traces, logs and windows that back an incident up.
-- REFERENCES (a foreign key) = the incident must exist first.
-- `ref` is deliberately NOT a foreign key to spans or logs: those rows are
-- deleted after a day, and the incident's history must outlive them.
CREATE TABLE incident_evidence (
    incident_id uuid NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
    kind        text NOT NULL CHECK (kind IN ('trace', 'log', 'window')),
    ref         text NOT NULL,
    detail      jsonb NOT NULL DEFAULT '{}',
    PRIMARY KEY (incident_id, kind, ref)
);

-- The incident's diary: every change of state, and why.
CREATE TABLE incident_events (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    incident_id uuid NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
    at          timestamptz NOT NULL DEFAULT now(),
    from_state  text,
    to_state    text NOT NULL,
    reason      jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX incident_events_incident ON incident_events (incident_id, at);
