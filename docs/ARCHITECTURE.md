# Architecture

## 1. The big picture in plain English

Think of it like a restaurant:

- The **API** is the front counter. It takes your order, writes a ticket, gives you a ticket number (`run_id`), and goes back to serving the next customer. It never cooks.
- **Redis Streams** is the ticket rail. Tickets wait there until a cook grabs one.
- **Workers** are the cooks. Each grabs a ticket, cooks it, and only throws the ticket away (ACK) once the dish is done. If a cook collapses mid-order, the ticket is still on the rail and another cook picks it up — and because every step was written down (checkpoint), they continue from where the first cook stopped instead of starting over.
- **Agents** are the recipe: plan the dish, cook each part, have a head chef taste it, serve.

## 2. Components

```mermaid
flowchart LR
    C[Client] -->|POST /v1/runs<br/>Idempotency-Key| API
    C -->|GET /stream SSE| API
    subgraph K8s namespace: agentflow
      ING[Ingress] --> API[API Deployment<br/>FastAPI, HPA]
      API -->|XADD job<br/>SET run state| R[(Redis<br/>StatefulSet, AOF)]
      W[Worker Deployment<br/>KEDA on lag] -->|XREADGROUP / XAUTOCLAIM<br/>checkpoint / XACK| R
    end
    W -->|OpenAI-compatible HTTP| LLM[vLLM / Ollama<br/>namespace: llm]
    W -->|allow-listed HTTPS| EXT[External tools]
    P[Prometheus] -.scrape.-> API & W
```

| Component | Responsibility | Scales on |
|---|---|---|
| API | Validate, persist, enqueue, report status, stream events | CPU (HPA) |
| Worker | Execute the agent graph, call LLM + tools, checkpoint | Queue lag (KEDA) |
| Redis | Run state, event log, job queue, idempotency keys, cancel flags | Vertical / managed HA |
| LLM server | Inference | GPUs (separate concern) |

## 3. The agent workflow

```mermaid
stateDiagram-v2
    [*] --> planner
    planner --> executor
    executor --> executor: more plan steps
    executor --> critic: all steps done
    critic --> executor: revise (≤ max_revisions)
    critic --> finalize: approve
    finalize --> [*]
```

**Planner** — one LLM call: "break this task into ≤5 concrete steps." If it returns garbage, we fall back to a 1-step plan (the task itself). Graceful degradation beats failure.

**Executor** — a bounded **ReAct** loop per step. Each iteration the model replies with either
`{"action":"tool","tool":"calculator","args":{...}}` or `{"action":"finish","result":"..."}`.
Tool output is fed back as `OBSERVATION: ...`. The loop stops at `max_react_iterations` no matter what.

**Critic** — reviews all step results against the task. `approve` → final answer. `revise` → appends a "fix this" step and loops back, capped at `max_revisions` so it can't ping-pong forever.

**Finalize** — marks the run completed.

### Why this pattern (plan → act → reflect)?
- Planning up front makes long tasks tractable for smaller models and gives humans a readable trace.
- ReAct grounds answers in tool results instead of model memory (fewer hallucinations on facts/math).
- A critic pass catches incomplete answers cheaply — one extra call vs. a wrong answer.
- Every loop is bounded. **Unbounded loops are the #1 production failure mode of agents.**

### Multi-agent option
`"workflow": "multi"` swaps in a different graph on the same engine: a **supervisor** node that dispatches assignments, and a **specialists** node that runs those assignments in parallel (each specialist = persona + its own tool subset + the shared bounded ReAct loop), writing results to a shared blackboard. Full details: [MULTI_AGENT.md](MULTI_AGENT.md).

```mermaid
stateDiagram-v2
    [*] --> supervisor
    supervisor --> specialists: dispatch (1..N, parallel)
    specialists --> supervisor
    supervisor --> finalize: finish / handoff cap
    finalize --> [*]
```

## 4. The graph engine (`app/graph.py`)

A ~80-line state machine. Nodes are `async (state) -> state`; routers are `(state) -> next_node_name`. After **every** node:

1. increment `graph_steps` and check the cap
2. compute the next node and store it in `state.current_node`
3. **write the whole state to Redis** (checkpoint)
4. emit a `node_finished` event

Because `current_node` is persisted, `Graph.run()` on a reloaded state simply continues from that node. That's the whole resume mechanism.

This is conceptually the same as **LangGraph's `StateGraph` + a checkpointer** (`add_node`, conditional edges, `MemorySaver`/`RedisSaver`). We hand-rolled it to (a) avoid framework lock-in, (b) keep every guarantee visible for review, and (c) have zero heavyweight deps. Swapping to LangGraph later is a mechanical change.

## 5. Delivery semantics & failure handling

Delivery is **at-least-once**. The relevant Redis primitives:

| Primitive | Role |
|---|---|
| `XADD agent:runs` | enqueue a job |
| `XREADGROUP ... >` | a worker takes a never-delivered job; it enters the **PEL** (pending entries list) |
| `XACK` | worker done; removed from PEL |
| `XAUTOCLAIM min-idle` | take over PEL entries nobody has touched for `claim_idle_ms` (owner died) |
| `XCLAIM ... JUSTID` (heartbeat) | the owner periodically re-claims its own job to reset idle time, so a slow-but-alive run isn't stolen |

Failure matrix:

| Failure | What happens |
|---|---|
| Worker pod killed / OOM / node lost | Job stays in PEL → reclaimed after `claim_idle_ms` → resumes at `current_node` |
| Rolling deploy (SIGTERM) | Worker stops reading, drains in-flight runs for `shutdown_grace_s`; unfinished ones resume elsewhere |
| LLM 429/5xx/timeout | Retried in-process with backoff; if exhausted, run left un-ACKed (transient) → redelivered |
| LLM returns non-JSON | One self-repair prompt; if still bad → run fails (deterministic, no retry) |
| Tool raises / times out | Converted into an `OBSERVATION` error; the model can recover |
| Agent loops | Capped by iterations / graph steps / tokens / wall-clock |
| Same job keeps crashing | `attempts > max_attempts` → `FAILED` + copied to `agent:runs:dlq` |
| Client retries POST | Same `Idempotency-Key` → same `run_id`, no duplicate work |
| User cancels | Flag checked before each node; run ends `CANCELLED` |

**Classifying errors is the key design choice**: *transient* (retry: network, 5xx, rate limit) vs *deterministic* (fail fast: bad input, budget exceeded, graph bug). Retrying deterministic errors just burns tokens.

**Idempotency caveat**: at-least-once means a node can run twice (crash after the side effect, before the checkpoint). Our nodes are pure (LLM + read-only tools) so that's harmless. A tool with side effects (send email, write DB) must use an idempotency key like `f"{run_id}:{node}:{step_index}"`.

## 6. Data model

`RunState` (`app/state.py`) is the checkpoint: task, status, plan, step index, step results, critique, revision count, final answer, `current_node`, counters (graph steps, tool calls, tokens, attempts), error, timestamps.

Redis keys:

```
run:{id}            JSON RunState              TTL 7d
run:{id}:events     Stream of progress events  capped ~1000, TTL 7d
run:{id}:cancel     cancel flag
idem:{key}          Idempotency-Key → run_id   TTL 24h
agent:runs          job stream (consumer group "workers")
agent:runs:dlq      dead letters
```

## 7. API

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/runs` | Submit `{task, metadata}`; optional `Idempotency-Key`; returns 202 + `Location` |
| GET | `/v1/runs/{id}` | Full state |
| GET | `/v1/runs/{id}/events?after=` | Event log (poll) |
| GET | `/v1/runs/{id}/stream` | Server-Sent Events (live) |
| POST | `/v1/runs/{id}/cancel` | Cooperative cancel (409 if already terminal) |
| GET | `/v1/queue` | Queue depth |
| GET | `/healthz` `/readyz` `/metrics` | Probes, Prometheus |

Liveness vs readiness: `/healthz` only says "process alive" (never check dependencies, or a Redis blip restarts every pod — a cascading failure). `/readyz` checks Redis so the pod is pulled from the load balancer while it can't serve.

## 8. Design decisions & trade-offs

| Decision | Alternatives | Why this one |
|---|---|---|
| Redis Streams | Kafka, RabbitMQ, SQS, Celery, Temporal | Already need Redis for state; consumer groups + PEL give at-least-once with tiny ops burden. Kafka is overkill at this volume; **Temporal** is the upgrade path for very long/complex workflows (durable timers, human-in-the-loop waits). |
| Separate API + worker | One service doing both | Independent scaling; slow LLM can't starve HTTP; deploys don't kill runs. |
| JSON-in-prompt tool calling | Native function calling | Works on every model incl. small local Qwen/Llama; native calling can be added per provider. |
| Hand-rolled graph | LangGraph, CrewAI, AutoGen | Transparency + no lock-in; concepts map 1:1 to LangGraph. |
| State as one JSON blob | Postgres rows per step | Simple, atomic checkpoint. Move to Postgres when you need querying/analytics/long retention. |
| Supervisor multi-agent | Swarm/handoff, fixed pipeline | Central control flow is easiest to bound, debug, and audit; swarm is more flexible but harder to reason about. |
| Workflow chosen per run | Separate deployments per workflow | One image, one queue; graphs are cheap objects. Split later if they need different scaling. |
| Polling cancel flag | Pub/sub interrupt | Cooperative cancellation at node boundaries is safe (no half-written state). |
| KEDA on lag | HPA on CPU | LLM-bound workers idle on I/O; CPU doesn't reflect backlog. |

## 9. What I'd add next (good "roadmap" answers)

1. **Evals in CI** — a golden set of tasks with expected answers / rubric graded by an LLM judge; block deploys on regression.
2. **Tracing** — OpenTelemetry spans per node / LLM call / tool call (Langfuse, Phoenix, or Tempo) for latency + cost attribution.
3. **Human-in-the-loop** — an `awaiting_approval` status before side-effecting tools.
4. **Postgres for state** + Redis only as the queue; enables run history queries.
5. **RAG** — replace `search_kb` with a vector store (pgvector, Qdrant, MongoDB Atlas Vector Search).
6. **Per-tenant quotas & rate limits**; OIDC at the ingress.
7. **Prompt/version registry** — store prompt version on each run for reproducibility.
8. **Semantic caching** of LLM calls for repeated sub-tasks.
