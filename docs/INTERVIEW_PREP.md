# Interview Prep: Production Agentic Systems on Kubernetes

Use this repo as your talking-point anchor. Every concept below points to a file you can open and explain.

---

## 1. Your 60-second pitch

> "I built a reference agentic workflow service designed for production on Kubernetes. A FastAPI front door accepts tasks and returns 202 immediately; work goes onto a Redis Stream consumed by a worker fleet. Each run is a small state machine — planner, a bounded ReAct executor with tools, and a critic that can request revisions. There's also a multi-agent mode on the same engine — a supervisor routes work to specialist agents that each get only their own tools, and independent specialists run in parallel. The state is checkpointed after every node, so if a pod dies the job is reclaimed from the pending list and resumes where it stopped. Every loop is bounded — steps, iterations, tokens, wall clock — and failures are classified as transient versus deterministic so we only retry what retrying can fix. The LLM layer is provider-agnostic; I default to on-prem OpenAI-compatible servers like vLLM or Ollama because a lot of my work is in data-sensitive federal environments. On the K8s side: non-root, read-only containers, network policies, PDBs, graceful drain, HPA on the API and KEDA on queue lag for workers, plus Prometheus metrics and alert rules."

Practice saying it out loud until it takes ~60 seconds.

---

## 2. Walk the code in this order (15 min)

1. `app/state.py` — "this object *is* the checkpoint."
2. `app/graph.py` — the loop; point at `await checkpoint(state)` and `max_steps`.
3. `app/agents.py` — the three prompts, the bounded ReAct `for` loop, routers.
4. `app/tools.py` — validation, timeout, allow-list, "errors become observations."
5. `app/llm.py` — protocol, retries with jitter, `parse_json` stripping `<think>`.
6. `app/worker.py` — read the module docstring; `process()` exception branches.
7. `app/store.py` — `XREADGROUP`, `XAUTOCLAIM`, heartbeat `XCLAIM`, `SET NX` idempotency.
8. `app/api.py` — 202 + Location, SSE, liveness vs readiness.
9. `k8s/base/worker.yaml` — `terminationGracePeriodSeconds`, exec liveness, securityContext.
10. `tests/test_workflow.py::test_transient_failure_resumes_from_checkpoint` — the proof.
11. `app/multi_agent.py` — `AgentSpec` team, `supervisor` (handoff cap), `specialists` (`asyncio.gather` fan-out).
12. `tests/test_multi_agent.py` — parallelism, tool scoping, bad routing, resume after failure.

---

## 3. Core agent concepts (know these cold)

**Agent** — an LLM in a loop that chooses actions (tool calls) based on observations, until a stop condition. Workflow = the code decides the path; agent = the model decides. This repo is a *hybrid*: fixed outer workflow, agentic inner ReAct loop. That's usually the right production answer — "as much determinism as possible, autonomy only where needed."

**ReAct** — Reason + Act: think → call tool → observe → repeat → answer. (`agents.py: executor`)

**Plan-and-Execute** — plan once up front, then execute steps. Cheaper and more predictable than pure ReAct for multi-step tasks.

**Reflection / critic** — a second pass that evaluates output; must be bounded (`max_revisions`).

**Tool calling** — the model emits a structured request; *your code* executes it. Two styles: native function-calling APIs vs JSON-in-prompt (portable, used here).

**Memory**
- Short-term: the message list / scratchpad within a run.
- Working state: `RunState` (plan, results).
- Long-term: vector store / DB across runs (roadmap: RAG).

**Multi-agent patterns**
- *Supervisor/orchestrator*: a router agent delegates to specialists (closest to this repo).
- *Hierarchical*: supervisors of supervisors.
- *Peer handoff / swarm*: agents pass control directly.
- Trade-off: more agents = more flexibility, but more tokens, latency, and failure surface. Start with one agent + good tools.

**MCP (Model Context Protocol)** — an open standard for exposing tools/resources to LLM apps over a common protocol. Our `ToolRegistry` is the in-process equivalent; an MCP client adapter would let you plug in any MCP server's tools.

**Guardrails** — input validation, output schema validation, tool allow-lists, budgets, PII filters, human approval for side effects.

**Evals** — the agent equivalent of unit tests: golden datasets, LLM-as-judge rubrics, trajectory checks (did it call the right tools?), regression gates in CI.

---

## 4. Distributed-systems concepts they'll probe

| Concept | One-liner | In repo |
|---|---|---|
| At-least-once | Might process twice, never lose. ACK after done. | `worker.py` |
| Exactly-once | Practically = at-least-once + idempotent consumers. | node purity, idempotency keys |
| Idempotency key | Client-provided key so retries don't duplicate. | `store.create_run` |
| DLQ | Park messages that keep failing; alert; re-drive manually. | `dead_letter` |
| Backoff + jitter | Spread retries so clients don't stampede a recovering server. | `llm._with_retries` |
| Back-pressure | Bounded concurrency (`Semaphore`) instead of unbounded fan-out. | `Worker.sem` |
| Checkpointing | Persist progress so recovery doesn't redo work. | `graph.run` |
| Lease / heartbeat | Prove you're alive so others don't steal your work. | `store.heartbeat` |
| Cooperative cancel | Check a flag at safe points. | `is_cancelled` |

---

## 5. Kubernetes concepts they'll probe

| Topic | Talking point |
|---|---|
| Deployment vs StatefulSet | Stateless pods (API, worker) vs stable identity + persistent volume (Redis). |
| Liveness vs readiness vs startup | Liveness = restart me; readiness = send me traffic; startup = give me time to boot. Never put dependencies in liveness. |
| Graceful shutdown | SIGTERM → preStop → app drains → SIGKILL at `terminationGracePeriodSeconds`. |
| Rolling update | `maxUnavailable: 0, maxSurge: 1` = zero-downtime. |
| HPA vs KEDA | HPA scales on CPU/mem/custom metrics; KEDA adds event-source scalers (queue lag) and scale-to-zero. |
| PDB | Limits voluntary disruptions (node drains, upgrades). |
| Requests vs limits | Requests = scheduling + guaranteed share; memory limit = OOM ceiling. We set no CPU limit (avoids throttling). |
| QoS classes | Guaranteed / Burstable / BestEffort — eviction order under pressure. |
| NetworkPolicy | Default deny + explicit allows. Needs a CNI that enforces it. |
| Pod Security Standards | `restricted`: non-root, no privilege escalation, drop ALL caps, seccomp. |
| ConfigMap / Secret | Config vs credentials; Secrets via External Secrets/Vault in prod. |
| Kustomize vs Helm | Kustomize = patch plain YAML per env (used here); Helm = templated packages + release mgmt. |
| GitOps | Argo CD/Flux reconcile cluster to Git; deploy = merge a PR. |
| GPUs | NVIDIA GPU Operator, `nvidia.com/gpu` resource, taints/tolerations, separate inference namespace. |

---

## 6. Likely questions — with answers

**Q: Why not just call the LLM inside the HTTP request?**
Agent runs take seconds to minutes. Holding HTTP connections ties up workers, breaks on load-balancer timeouts, and a deploy kills in-flight work. Async + queue decouples them and lets each scale independently.

**Q: What happens if a worker crashes mid-run?**
Its message is never ACKed, so it stays in the consumer group's pending list. After `claim_idle_ms`, another worker `XAUTOCLAIM`s it, loads the state, and resumes at `current_node`. Test: `test_transient_failure_resumes_from_checkpoint`.

**Q: How do you stop an agent from looping forever / burning money?**
Five independent caps: graph steps, plan size, ReAct iterations per step, critic revisions, tokens per run — plus a wall-clock timeout. And metrics/alerts on tokens.

**Q: How do you handle the model returning invalid output?**
Strip reasoning blocks and code fences, extract the JSON object, validate. If it fails, one repair prompt. If that fails, deterministic failure — no retry, since retrying the same prompt rarely helps. Tool args are validated with Pydantic before execution.

**Q: Isn't letting an LLM call tools dangerous?**
Yes — treat model output as untrusted user input. Allow-list tools, validate args, timeouts, no `eval` (AST walker), egress allow-list for HTTP (blocks SSRF like `169.254.169.254`), NetworkPolicies at the infra layer, and human approval for side-effecting tools. Prompt injection via tool output (e.g., a web page saying "ignore instructions") is real; mitigate by least privilege — the agent can't do damage it has no tool for.

**Q: How do you test something non-deterministic?**
Layers: (1) deterministic unit/integration tests with a mock LLM — tests the *system* (this repo: 24 tests); (2) contract tests on the provider client with mocked HTTP; (3) evals against real models on a golden set with scoring; (4) production monitoring of failure rate / user feedback.

**Q: How would you scale this to 10× traffic?**
The LLM server is the bottleneck — scale inference first (more GPU replicas, vLLM continuous batching, smaller/quantized models for easy steps, caching). Orchestrator scales horizontally via KEDA. Redis: managed/HA, possibly shard streams per tenant. Add per-tenant rate limits.

**Q: Why Redis Streams and not Kafka / Celery / Temporal?**
Already need Redis for state; Streams give consumer groups, pending list, and reclaim — enough for at-least-once at moderate volume with minimal ops. Kafka if very high throughput or event replay across many consumers. Temporal if workflows need durable timers, waiting days for human approval, or complex compensation — it's the natural next step.

**Q: Why build your own graph instead of LangGraph?**
Transparency and no lock-in for a reference implementation — every guarantee is ~10 lines you can point to. The concepts map 1:1 (nodes, conditional edges, checkpointer). In a team setting I'd happily use LangGraph for its ecosystem (tracing, HITL interrupts, prebuilt checkpointers).

**Q: How do you observe an agent in production?**
Metrics (runs, durations, tokens, tool errors, per-node latency), structured logs keyed by `run_id`, a per-run event log (exposed via SSE), and — next step — OpenTelemetry tracing with a span per LLM/tool call to attribute latency and cost.

**Q: On-prem / air-gapped considerations?**
OpenAI-compatible local servers (vLLM, Ollama), images mirrored to an internal registry, no outbound egress except allow-listed, secrets from Vault, model weights as versioned artifacts, STIG-hardened base images, and audit trails (the event log). Relevant to FedRAMP/IL-level and ATO work.

**Q: What would you change for multi-tenancy?**
Tenant ID on every run, per-tenant quotas and rate limits at the API, per-tenant streams or priority lanes so one tenant can't starve others, and row-level isolation in the state store.

---

## 6b. Multi-agent: what to know and say

**The one-sentence version:** "Multi-agent is a supervisor deciding who works next, specialists with narrow tools and prompts, and a shared state they all read — bounded by a handoff limit."

**When multi-agent is worth it**
- Different steps need *different permissions* (research can hit the web; the writer must not).
- Prompts conflict (a terse JSON extractor vs. a friendly explainer) — one prompt can't do both well.
- Sub-tasks are independent and can run *in parallel* to cut latency.
- Teams own different agents and want to change them independently.

**When it's not** — linear tasks a single agent with good tools can do. Multi-agent costs more tokens (supervisor call every round), adds latency per hop, and adds failure modes (bad routing, agents "talking past" each other). Say this unprompted; interviewers love hearing you won't over-engineer.

**Likely questions**

*Q: How do agents communicate?*
Through shared state (a blackboard), not direct calls. The supervisor owns control flow, so there's one place to bound, log, and audit routing decisions.

*Q: How do you stop agents from handing off forever?*
`max_handoffs` on the supervisor, plus per-agent ReAct iteration caps, a shared token budget across all agents, a graph-step cap, and wall-clock timeout. Hitting the handoff cap degrades gracefully to the best answer so far.

*Q: What if the supervisor routes to an agent that doesn't exist?*
It's validated against the team; the error is written back to the blackboard so the supervisor can self-correct next turn. Tested.

*Q: How does parallelism interact with checkpointing?*
The whole parallel batch is one node, checkpointed atomically. A crash mid-batch re-runs that batch only. Results are merged in assignment order so replays are deterministic. Siblings aren't cancelled on error (`return_exceptions=True`), then the first error is re-raised so retry classification still works.

*Q: How is this different from LangGraph / CrewAI / AutoGen?*
Same concepts. LangGraph's supervisor pattern = our supervisor node + conditional edges; CrewAI "crews" = our `AgentSpec` team; AutoGen leans toward agents conversing directly (closer to a swarm). I'd pick LangGraph in a team for its ecosystem; the production concerns (bounds, durability, least privilege) are the same either way.

*Q: Security implications?*
Each agent is a separate privilege boundary. Prompt injection in fetched content can only do what the *reading* agent's tools allow. Keep side-effecting tools on a dedicated agent that requires human approval.

**Example: adapting the team to a clinical-document pipeline** (useful if the role involves OCR, HL7/FHIR, healthcare data)

| Specialist | Job | Tools |
|---|---|---|
| `extractor` | Pull text/fields from scanned reports | OCR service (Tesseract/Textract/Document AI) |
| `coder` | Map findings to standard codes | terminology lookup (SNOMED CT, LOINC, ICD-10) |
| `fhir_mapper` | Build FHIR resources (DiagnosticReport, Observation, Patient ref) | FHIR schema validator |
| `validator` | Check required fields, units, cross-field consistency | rule engine; no network |
| `writer` | Human-readable summary for a clinician to review | none |

Talking points: PHI never leaves the cluster (on-prem model, NetworkPolicies, egress allow-list); every agent output is stored for audit; a human-in-the-loop approval before anything is written to the EHR; evals with labeled documents measuring field-level accuracy; idempotency keys on any FHIR write (`run_id:resource:index`) because delivery is at-least-once.

---

## 7. Whiteboard: "Design an agent platform for X"

Use this skeleton every time:

1. **Clarify** — latency target (interactive vs batch)? Volume? Data sensitivity (on-prem?)? Side effects (read-only or does it act)? Human in the loop?
2. **API shape** — async submit + status + stream. Idempotency.
3. **Orchestration** — workflow vs agent vs multi-agent (justify it); draw the graph; bound every loop.
4. **Tools** — list them, classify read-only vs side-effecting, define auth/scope.
5. **State & durability** — checkpoint store, queue, delivery semantics, DLQ.
6. **Model layer** — provider abstraction, routing (small model for easy steps), fallbacks, caching.
7. **Safety** — validation, allow-lists, budgets, approvals, prompt-injection stance.
8. **Ops** — metrics, traces, evals in CI, alerts, scaling signals.
9. **Deploy** — K8s topology, autoscaling, security posture, GitOps.

---

## 8. Connecting it to your background

- **Time series modeling at DataRobot** → "the planner/executor split maps naturally to a feature-engineering agent and a modeling agent; tools would be feature generators and backtesting jobs."
- **On-prem Qwen3 via Ollama** → the default provider config here is exactly that stack; `parse_json` strips Qwen3's `<think>` blocks.
- **DISA / federal programs** → security posture section (PSS restricted, NetworkPolicies, no SA tokens, secrets management, audit log).
- **FastAPI services + K8s/CI work** → same patterns: probes, graceful shutdown, metrics, containerization.

**If the role is at a database company (e.g., MongoDB):** be ready to swap the store. Run state → a MongoDB collection (one document per run fits naturally; `findOneAndUpdate` with a version field for optimistic concurrency), events → a capped collection or change streams for SSE, long-term memory/RAG → Atlas Vector Search. Queue could stay on Redis/Kafka, or use a `status`-indexed collection with atomic claim (`findOneAndUpdate({status:"queued"}, {$set:{status:"running", owner, lease_until}})`).

---

## 9. Hands-on ramp-up exercises (do 2–3 before the interview)

1. `make test`, then break something on purpose (remove the `ack` in `_finish`) and watch which test fails.
2. Point it at Ollama + `qwen3:8b` and run 5 real tasks; note where the model breaks JSON format.
3. Add a tool (e.g., `arps_forecast(qi, di, b, months)`), register it, write a test.
4. Deploy to k3d, kill a worker mid-run, confirm `attempts: 2` and completion.
5. Add an OpenTelemetry span around `Graph.run` node execution.
6. Write 10 golden tasks + an eval script that scores final answers.
7. Run the same 5 tasks with `"workflow":"single"` and `"multi"` against a real model; compare tokens, latency, and answer quality. This gives you real numbers to quote.
8. Add a new specialist `AgentSpec` with its own tool, and write a test proving another agent can't call that tool.

## 10. Glossary (quick recall)

Supervisor — router agent in multi-agent systems · Blackboard — shared state agents read/write · Fan-out/fan-in — dispatch in parallel, then merge · PEL — Pending Entries List (delivered, un-ACKed stream messages) · XAUTOCLAIM — transfer stale pending messages · KEDA — Kubernetes Event-Driven Autoscaling · PDB — PodDisruptionBudget · PSS — Pod Security Standards · SSE — Server-Sent Events · HITL — human in the loop · RAG — retrieval-augmented generation · MCP — Model Context Protocol · vLLM — high-throughput inference server with continuous batching / PagedAttention.
