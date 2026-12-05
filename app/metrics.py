"""Prometheus metrics. Scraped from :8000/metrics (api) and :9000/metrics (worker)."""
from prometheus_client import Counter, Gauge, Histogram

RUNS_SUBMITTED = Counter("agent_runs_submitted_total", "Runs accepted by the API")
RUNS_FINISHED = Counter("agent_runs_finished_total", "Runs reaching a terminal state", ["status"])
RUN_DURATION = Histogram(
    "agent_run_duration_seconds", "Wall-clock run duration",
    buckets=(1, 5, 10, 30, 60, 120, 300, 600, 1200),
)
RUNS_INFLIGHT = Gauge("agent_runs_inflight", "Runs currently executing on this worker")
NODE_DURATION = Histogram("agent_node_duration_seconds", "Graph node latency", ["node"])
LLM_LATENCY = Histogram("agent_llm_latency_seconds", "LLM call latency", ["provider"])
LLM_TOKENS = Counter("agent_llm_tokens_total", "Tokens consumed", ["direction"])
LLM_ERRORS = Counter("agent_llm_errors_total", "LLM call failures", ["provider", "kind"])
TOOL_CALLS = Counter("agent_tool_calls_total", "Tool invocations", ["tool", "ok"])
REDELIVERIES = Counter("agent_job_redeliveries_total", "Jobs reclaimed from dead/slow workers")
DEAD_LETTERED = Counter("agent_jobs_dead_lettered_total", "Jobs moved to the DLQ")
HTTP_REQUESTS = Counter("agent_http_requests_total", "API requests", ["method", "route", "code"])
AGENT_DISPATCHES = Counter("agent_specialist_dispatches_total", "Multi-agent specialist invocations", ["agent", "ok"])
