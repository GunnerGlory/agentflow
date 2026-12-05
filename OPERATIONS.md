# Operations Runbook

## Golden signals

| Signal | Metric / query |
|---|---|
| Throughput | `sum(rate(agent_runs_finished_total[5m])) by (status)` |
| Error rate | failed / all finished (see `AgentRunFailureRateHigh`) |
| Latency | `histogram_quantile(0.95, sum by (le)(rate(agent_run_duration_seconds_bucket[5m])))` |
| Saturation | queue depth (`GET /v1/queue`, KEDA lag), `agent_runs_inflight` |
| Cost | `rate(agent_llm_tokens_total[1h])` by direction |
| Per-node latency | `agent_node_duration_seconds` by `node` |
| Multi-agent mix | `sum by (agent, ok)(rate(agent_specialist_dispatches_total[15m]))` |
| Tool health | `agent_tool_calls_total{ok="false"}` by `tool` |

Logs are JSON, one line per event, always with `run_id` when inside a run:
```bash
kubectl -n agentflow logs deploy/agentflow-worker | jq 'select(.run_id=="<id>")'
```

## Debugging a single run

```bash
curl -s $BASE/v1/runs/<id> | jq '{status, current_node, attempts, error, plan, step_results}'
curl -s $BASE/v1/runs/<id>/events | jq -r '.[] | "\(.kind)\t\(.data)"'
```
`current_node` tells you exactly where it is (or where it died). `attempts > 1` means it was redelivered.

For multi-agent runs, inspect who did what:
```bash
curl -s $BASE/v1/runs/<id> | jq '{handoffs, pending, agents: [.agent_outputs[] | {agent, instruction, output}]}'
```
- `handoffs` at the max + no writer output → supervisor never decided to finish; tighten its prompt or use a stronger model for the supervisor role.
- `system` entries saying "Unknown agent" → supervisor is hallucinating agent names; check team descriptions in `DEFAULT_TEAM`.

## Alerts

### High failure rate
1. Group failures by `error` prefix:
   `redis-cli --scan --pattern 'run:*' | ...` or, faster, check worker logs: `jq 'select(.status=="failed")'`.
2. `BudgetExceeded` → model is looping or prompts grew; check `agent_tool_calls_total`, lower temperature, check model version change.
3. `ValueError ... no JSON` → model isn't following the format (common after swapping to a smaller model). Tighten prompt, enable native JSON mode, or use a bigger model.
4. `GraphError exceeded max_graph_steps` → critic keeps asking for revisions; inspect `critique`.
5. `run exceeded Ns` → LLM slow; see *Slow LLM*.

### Dead-letter queue
```bash
kubectl -n agentflow exec sts/agentflow-redis -- redis-cli XRANGE agent:runs:dlq - + COUNT 20
```
Each entry has `run_id` and `reason`. Fix the cause, then re-drive:
```bash
# reset attempts and re-enqueue one run
redis-cli GET run:<id>  # inspect
redis-cli XADD agent:runs '*' run_id <id>   # after editing state.status back to "queued", attempts to 0
```

### Slow LLM
- `agent_llm_latency_seconds` p95 up + `agent_llm_errors_total{kind="http_429"}` → inference server saturated: scale vLLM replicas / GPUs, or reduce `AGENT_WORKER_CONCURRENCY` (back-pressure is better than timeouts).
- Ollama specifically: `ollama ps` — if the model shows CPU instead of GPU, it fell back to CPU (VRAM too small or driver issue).

### Redeliveries
Spikes mean workers are dying mid-run.
```bash
kubectl -n agentflow get pods -l app.kubernetes.io/component=worker
kubectl -n agentflow describe pod <pod> | grep -A5 "Last State"   # OOMKilled? Evicted?
```
- OOMKilled → raise memory limit or lower concurrency.
- Liveness failures → event loop blocked (sync call in async code). Look for CPU-heavy tools; move them to `asyncio.to_thread`.
- If runs are being stolen while alive: heartbeat interval too close to `claim_idle_ms`.

## Routine ops

| Task | Command |
|---|---|
| Scale workers manually | `kubectl -n agentflow scale deploy/agentflow-worker --replicas=5` (KEDA will override in prod) |
| Change config | edit ConfigMap → `kubectl -n agentflow rollout restart deploy/agentflow-worker deploy/agentflow-api` |
| Roll back | `kubectl -n agentflow rollout undo deploy/agentflow-worker` (or revert the GitOps commit) |
| Drain a node | `kubectl drain <node> --ignore-daemonsets` — PDBs keep ≥1 API pod; worker runs drain/resume |
| Queue depth | `curl $BASE/v1/queue` or `redis-cli XINFO GROUPS agent:runs` |
| Pending (in-flight) jobs | `redis-cli XPENDING agent:runs workers` |

## Capacity planning (back-of-envelope)

```
runs/min capacity ≈ (worker_pods × concurrency) × 60 / avg_run_seconds
```
Example: 5 pods × 4 = 20 concurrent; avg run 30 s → ~40 runs/min.
LLM calls per run ≈ 1 (plan) + steps × (1–3) + 1 (critic) for `single`; for `multi` ≈ handoffs + Σ specialists × (1–3). Multi-agent runs are usually 1.5–3× the tokens of single — but parallel specialists can make wall-clock time *lower*. The LLM server is almost always the bottleneck — size it first.
