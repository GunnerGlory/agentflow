# AgentFlow

A production-shaped **agentic workflow service** that runs on Kubernetes.

A user submits a task over HTTP. A **planner** agent breaks it into steps, an **executor** agent works each step using tools (ReAct loop), a **critic** agent checks the result and can send it back for revision, and the final answer is stored and streamed back. Everything is durable, observable, bounded, and horizontally scalable.

Two workflows, chosen per run with `"workflow"`:
- **`single`** (default) — planner → ReAct executor → critic.
- **`multi`** — a **supervisor** agent routes work to **specialist agents** (researcher, analyst, writer), each with its own tool allow-list; independent specialists run **in parallel**. See [docs/MULTI_AGENT.md](docs/MULTI_AGENT.md).

```
client ──POST /v1/runs──▶ API (FastAPI) ──XADD──▶ Redis Stream ──XREADGROUP──▶ Worker pods
   ▲                         │                                                   │
   └──── SSE /stream ◀───────┴──── run state + events (Redis) ◀── checkpoint ────┘
                                                                     │
                                                    planner → executor ⟲ tools → critic → finalize
                                                                     │
                                                         LLM: Ollama / vLLM / Anthropic / Mock
```

## Why it's "production level"

| Concern | How it's handled | Where |
|---|---|---|
| Long-running work | API returns `202 Accepted`; workers do the work async | `app/api.py` |
| Durability | Redis Streams consumer group, ACK only on terminal state | `app/store.py` |
| Pod crashes | Un-ACKed jobs reclaimed via `XAUTOCLAIM`, resumed from last checkpoint | `app/worker.py` |
| Duplicate submits | `Idempotency-Key` header with `SET NX` | `app/store.py` |
| Poison messages | Attempt counter → dead-letter stream after N tries | `app/worker.py` |
| Runaway agents | Caps on graph steps, plan size, ReAct iterations, revisions, tokens, wall time | `app/config.py` |
| Bad LLM output | JSON parsing w/ `<think>` stripping + one self-repair retry | `app/llm.py`, `app/agents.py` |
| Flaky LLM server | Exponential backoff + jitter on 429/5xx/timeouts only | `app/llm.py` |
| Unsafe tools | Pydantic arg validation, timeouts, AST-only calculator, HTTPS egress allow-list | `app/tools.py` |
| Graceful deploys | SIGTERM drain, preStop hook, `maxUnavailable: 0`, PDBs | `app/worker.py`, `k8s/` |
| Autoscaling | HPA for API; KEDA on queue lag for workers | `k8s/` |
| Observability | Prometheus metrics, JSON logs w/ `run_id`, SSE event stream, alert rules | `app/metrics.py`, `k8s/overlays/prod` |
| Security | Non-root, read-only rootfs, dropped caps, PSS `restricted`, NetworkPolicies, no SA token | `k8s/base` |
| Multi-agent safety | Per-agent tool scoping, handoff cap, parallel fan-out with atomic checkpoint | `app/multi_agent.py` |
| Vendor neutrality | `LLMClient` protocol; on-prem OpenAI-compatible servers first | `app/llm.py` |

## Quick start (no GPU, no cloud)

```bash
pip install -e '.[dev]'
make test                         # 24 tests, uses fakeredis + MockLLM

# run it for real (needs a Redis on :6379)
make run-api      # terminal 1
make run-worker   # terminal 2
curl -XPOST localhost:8000/v1/runs -H 'content-type: application/json' \
     -d '{"task":"What is (125*4)-17?"}'
curl -N localhost:8000/v1/runs/<run_id>/stream     # live progress

# multi-agent version of the same task
curl -XPOST localhost:8000/v1/runs -H 'content-type: application/json' \
     -d '{"task":"What is (125*4)-17? Also explain redis streams.","workflow":"multi"}'
```

Or everything in Docker: `docker compose up --build`.

**Use a real local model (Ollama + Qwen3):**
```bash
export AGENT_LLM_PROVIDER=openai AGENT_LLM_BASE_URL=http://localhost:11434/v1 AGENT_LLM_MODEL=qwen3:8b
```

## Kubernetes

```bash
make k3d-up          # local cluster
make deploy-dev      # build image, import, kubectl apply -k k8s/overlays/dev
make smoke           # submit a single- and a multi-agent run through the ingress; assert both complete
```
Production: `kubectl apply -k k8s/overlays/prod` (KEDA + Prometheus Operator + cert-manager expected). See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Layout

```
app/
  api.py           HTTP API: submit, status, events, SSE stream, cancel, probes, metrics
  worker.py        Queue consumer: claim, heartbeat, run graph, ack/retry/DLQ, graceful drain
  agents.py        Single-agent: Planner / Executor (ReAct) / Critic / Finalize + shared ReAct loop
  multi_agent.py   Multi-agent: Supervisor + specialist AgentSpecs, parallel fan-out/fan-in
  workflows.py     Registry: {"single": graph, "multi": graph}
  graph.py         Tiny state-machine engine with checkpoint-per-node
  llm.py           Provider abstraction: OpenAI-compatible, Anthropic, Mock; retries
  tools.py         Tool registry + calculator, http_get, search_kb
  store.py         Redis run store, event log, job stream, DLQ
  state.py         RunState model (the checkpoint)
  config.py        Env-driven settings (AGENT_*)
k8s/base           Namespace, SA, ConfigMap, Secret, Redis, API, Worker, HPA, PDB, NetPol, Ingress
k8s/overlays/dev   k3d: 1 replica, mock LLM, Traefik
k8s/overlays/prod  vLLM, KEDA, ServiceMonitor, PrometheusRule, TLS
docs/              Architecture, Deployment, Operations runbook, local troubleshooting, Interview prep
```

## Docs

- [Architecture & design decisions](docs/ARCHITECTURE.md)
- [Multi-agent workflow](docs/MULTI_AGENT.md)
- [Deployment guide](docs/DEPLOYMENT.md)
- [Operations runbook](docs/OPERATIONS.md)
- [Local troubleshooting](docs/TROUBLESHOOTING.md) ← `make env` / Redis / queued runs
- [Interview prep](docs/INTERVIEW_PREP.md) ← start here if you're ramping up
