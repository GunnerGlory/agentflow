# Multi-Agent Workflow

AgentFlow ships two workflows that share the same engine, queue, checkpointing, and Kubernetes deployment. You pick one per run:

```bash
curl -XPOST $BASE/v1/runs -H 'content-type: application/json' \
  -d '{"task":"What is (125*4)-17? Also explain redis streams.","workflow":"multi"}'
```

| | `single` (default) | `multi` |
|---|---|---|
| Shape | planner → executor (ReAct) → critic | supervisor ⇄ specialist agents |
| Who decides the path | Fixed pipeline; model only picks tools | Supervisor LLM picks which agent goes next |
| Tools | One agent sees all tools | Each specialist sees only its own tools |
| Parallelism | Sequential steps | Independent specialists run concurrently |
| Best for | Linear, well-scoped tasks | Tasks mixing distinct skills (research + math + writing), or needing isolation between capabilities |
| Cost | Lower, predictable | Higher (supervisor call per round + per-agent loops) |

## 1. Plain-English version

Think of a project lead and a small team:

- The **supervisor** (project lead) reads the task and the team's notes so far, then either hands out assignments or says "we're done, here's the answer."
- **Specialists** each have one job and only the equipment for that job. The researcher can look things up but can't do math tools; the analyst has a calculator but no internet; the writer has no tools at all — just the team's notes.
- Everyone writes results on a shared **whiteboard** (the "blackboard": `state.agent_outputs`). Specialists don't talk to each other directly; the lead decides who works next.
- If two assignments don't depend on each other, the lead hands them out at the same time and they work **in parallel**.

## 2. Flow

```mermaid
flowchart TD
    T[task] --> S{supervisor}
    S -- dispatch 1..N --> F[[specialists node<br/>asyncio.gather fan-out]]
    F --> R1[researcher<br/>tools: search_kb, http_get]
    F --> R2[analyst<br/>tools: calculator]
    F --> R3[writer<br/>tools: none]
    R1 & R2 & R3 -- fan-in to blackboard --> S
    S -- finish --> Z[finalize] --> E((END))
    S -- handoffs >= max --> Z
```

Example trace (mock model, real run):

```
supervisor  → dispatch [researcher, analyst]     (parallel)
specialists → researcher: "Notes: Redis Streams + consumer groups give at-least-once…"
              analyst:    "Calculated value: 483"
supervisor  → dispatch [writer]
specialists → writer:     "Final answer: 483."
supervisor  → finish
finalize    → completed
```

## 3. Code map

| Piece | File | What to point at |
|---|---|---|
| Agent definitions | `app/multi_agent.py` | `AgentSpec` + `DEFAULT_TEAM` — agents are data |
| Supervisor node | `MultiAgentWorkflow.supervisor` | handoff cap, unknown-agent feedback, `max_parallel_agents` |
| Fan-out / fan-in | `MultiAgentWorkflow.specialists` | `asyncio.gather(..., return_exceptions=True)` then re-raise |
| Tool scoping | `ToolRegistry.subset` in `app/tools.py` | least privilege per agent |
| Shared ReAct loop | `Workflow.react` in `app/agents.py` | same bounded loop used by both workflows |
| Workflow registry | `app/workflows.py` | `{"single": ..., "multi": ...}` |
| Selection | `RunState.workflow`, `Worker.process` | worker picks the graph per run |

## 4. Production properties

**Bounded.** `AGENT_MAX_HANDOFFS` (default 6) caps supervisor decisions. When it's hit, the run finishes with the best available answer (last writer output, else all notes) instead of failing. Every single-agent guardrail still applies: ReAct iterations per specialist, token budget across all agents, graph steps, wall clock.

**Durable.** The supervisor and the whole parallel batch are each one graph node, so each is checkpointed atomically. If the writer's LLM call fails with a 503, the run is redelivered and resumes at `specialists` — the researcher's and analyst's work is *not* redone (`test_multi_agent_resumes_after_transient_failure`).

**Parallel but deterministic.** Results are appended in assignment order, not completion order, so replays and tests are stable. Parallel agents all see the same blackboard snapshot (they can't see each other's in-flight work — by design, since they were judged independent).

**Error semantics preserved.** `gather(return_exceptions=True)` lets every sibling finish (no half-cancelled work), then re-raises the first error so the worker still classifies it: `LLMError` → leave un-ACKed and redeliver; `BudgetExceeded` → fail fast.

**Self-correcting routing.** If the supervisor names an agent that doesn't exist, a `system` note goes on the blackboard ("Unknown agent 'x'. Valid agents: …") so the next supervisor turn can fix it. Bad routing can't loop forever because of the handoff cap.

**Least privilege.** A prompt injection that reaches the writer (e.g., via a researched web page) can't make network calls — the writer has no tools. Tested in `test_specialist_cannot_use_unassigned_tool`.

**Observable.** `agent_specialist_dispatches_total{agent, ok}` plus all existing metrics; the run's `agent_outputs` and `handoffs` show exactly who did what.

## 5. Adding or changing agents

Add an `AgentSpec` — no new graph code:

```python
AgentSpec(
    "forecaster",
    "Fits decline curves and produces production forecasts.",
    "You are a reservoir engineer. Use the forecasting tool; report parameters and assumptions.",
    ["arps_forecast"],          # register the tool in build_registry first
)
```

Pass a custom team with `MultiAgentWorkflow(base, tools, s, team=[...])`. In a real system you'd load specs from YAML or a DB so they can change without a deploy (and version them, storing the version on each run).

## 6. Other multi-agent patterns (and how this code would change)

| Pattern | Idea | Change needed |
|---|---|---|
| **Supervisor** (this repo) | Central router + specialists | — |
| **Hierarchical** | Supervisors of supervisor teams | A specialist's `react` is replaced by running a nested `MultiAgentWorkflow` graph |
| **Handoff / swarm** | Agents pass control directly ("transfer to analyst") | Specialist returns `{"action":"handoff","to":...}`; router reads it instead of a supervisor |
| **Debate / jury** | Several agents answer, a judge picks | Dispatch the same instruction to N agents, add a judge node |
| **Map-reduce** | Split big input into chunks, process in parallel, merge | Supervisor emits one assignment per chunk; writer reduces |
| **Pipeline** | Fixed sequence of specialists | Hard-code routing; no supervisor LLM (cheaper, more predictable) |

Rule of thumb for interviews: **start with the simplest thing (single agent + good tools), move to multi-agent only when you need separation of tools/permissions, parallelism, or specialized prompts that conflict with each other.** More agents means more tokens, more latency, and more ways to fail.
