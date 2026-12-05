# Deployment Guide

## Prerequisites

| Tool | Why |
|---|---|
| Docker | build the image |
| kubectl ≥ 1.27 | apply manifests (has kustomize built in: `kubectl apply -k`) |
| k3d (local) | k3s-in-Docker cluster with Traefik + metrics-server |
| Helm (prod) | install KEDA, kube-prometheus-stack, cert-manager, ingress-nginx |

## 1. Local Kubernetes with k3d (≈5 minutes)

```bash
make k3d-up                 # 1 server + 2 agents, ingress on localhost:8080
make deploy-dev             # docker build → k3d image import → kubectl apply -k k8s/overlays/dev
kubectl -n agentflow get pods
make smoke                  # submits "What is (125*4)-17?" and asserts status=completed
```

Watch it work:
```bash
kubectl -n agentflow logs -f deploy/agentflow-worker
curl -N localhost:8080/v1/runs/<run_id>/stream
```

The dev overlay uses the **MockLLM**, so no GPU is needed. To point it at Ollama on your host:
```bash
kubectl -n agentflow patch configmap agentflow-config --type merge -p \
  '{"data":{"AGENT_LLM_PROVIDER":"openai","AGENT_LLM_BASE_URL":"http://host.k3d.internal:11434/v1","AGENT_LLM_MODEL":"qwen3:8b"}}'
kubectl -n agentflow rollout restart deploy/agentflow-worker
```
> Ollama must listen on `0.0.0.0` (`OLLAMA_HOST=0.0.0.0:11434` in its systemd unit). The dev NetworkPolicy allows egress on 443 and to namespace `llm`; for host access on 11434 add an egress rule or temporarily delete the `worker` NetworkPolicy.

**Chaos test the durability claims:**
```bash
# submit a few runs, then kill a worker mid-flight
kubectl -n agentflow delete pod -l app.kubernetes.io/component=worker --wait=false
# after ~60s (claim_idle_ms) the runs are reclaimed and finish; check:
curl -s localhost:8080/v1/runs/<id> | jq '.status, .attempts'
```

## 2. Production

### 2.1 Cluster add-ons

```bash
helm repo add kedacore https://kedacore.github.io/charts
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo add jetstack https://charts.jetstack.io
helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx

helm install keda kedacore/keda -n keda --create-namespace
helm install kps prometheus-community/kube-prometheus-stack -n monitoring --create-namespace
helm install cert-manager jetstack/cert-manager -n cert-manager --create-namespace --set crds.enabled=true
helm install ingress-nginx ingress-nginx/ingress-nginx -n ingress-nginx --create-namespace
```
Your CNI must enforce NetworkPolicy (Calico, Cilium; k3s's default flannel+kube-router does).

### 2.2 LLM serving
The prod overlay expects an OpenAI-compatible server at `http://vllm.llm.svc.cluster.local:8000/v1`. Typical setup: vLLM Deployment on GPU nodes (`nvidia.com/gpu: 1`, NVIDIA GPU Operator installed), node taints/tolerations so only inference lands on GPUs. Keep inference in its **own namespace** with its own scaling — it has completely different resource economics than the orchestrator.

For a hosted model instead: set `AGENT_LLM_PROVIDER=anthropic` (or `openai` with a cloud base URL) and put the key in the secret.

### 2.3 Secrets
`k8s/base/secret.yaml` is a placeholder. In production use **External Secrets Operator** (pulls from Vault / AWS Secrets Manager / Azure Key Vault) or **Sealed Secrets**. Never commit keys.

### 2.4 Image
CI should: run `pytest`, `ruff`, build, scan (Trivy/Grype), sign (cosign), push, then update the overlay with an **immutable digest**:
```bash
cd k8s/overlays/prod && kustomize edit set image agentflow=registry.example.com/agentflow@sha256:<digest>
```
With GitOps (Argo CD / Flux) that commit *is* the deploy.

### 2.5 Apply
```bash
kubectl apply -k k8s/overlays/prod
kubectl -n agentflow rollout status deploy/agentflow-api
kubectl -n agentflow rollout status deploy/agentflow-worker
BASE_URL=https://agents.example.com make smoke
```

### 2.6 Redis for real
The bundled single-replica StatefulSet with AOF is fine for dev and modest prod. For HA, use a managed Redis (ElastiCache, Memorystore, Azure Cache) or Redis with Sentinel, set `maxmemory-policy noeviction` (evicting queue entries = silent data loss), and update `AGENT_REDIS_URL` plus the KEDA trigger address.

## 3. Configuration reference

All settings are env vars (`AGENT_` prefix) from `app/config.py`, supplied by the ConfigMap/Secret.

| Var | Default | Notes |
|---|---|---|
| `AGENT_REDIS_URL` | `redis://localhost:6379/0` | |
| `AGENT_LLM_PROVIDER` | `mock` | `mock` \| `openai` \| `anthropic` |
| `AGENT_LLM_BASE_URL` | `http://localhost:11434/v1` | any OpenAI-compatible server |
| `AGENT_LLM_MODEL` | `qwen3:8b` | |
| `AGENT_LLM_API_KEY` | | Secret |
| `AGENT_API_KEY` | | Secret; enables `X-API-Key` auth |
| `AGENT_WORKER_CONCURRENCY` | 4 | runs per worker pod (async) |
| `AGENT_RUN_TIMEOUT_S` | 600 | wall-clock cap per attempt |
| `AGENT_CLAIM_IDLE_MS` | 60000 | how long before a dead worker's job is reclaimed |
| `AGENT_HEARTBEAT_INTERVAL_S` | 15 | must be well under `claim_idle_ms` |
| `AGENT_SHUTDOWN_GRACE_S` | 90 | must be < pod `terminationGracePeriodSeconds` (120) |
| `AGENT_MAX_ATTEMPTS` | 3 | then dead-letter |
| `AGENT_MAX_GRAPH_STEPS` / `MAX_PLAN_STEPS` / `MAX_REACT_ITERATIONS` / `MAX_REVISIONS` | 25 / 5 / 6 / 2 | loop guardrails |
| `AGENT_MAX_TOKENS_PER_RUN` | 60000 | cost guardrail |
| `AGENT_MAX_HANDOFFS` | 6 | multi-agent: supervisor decisions per run |
| `AGENT_MAX_PARALLEL_AGENTS` | 3 | multi-agent: specialists dispatched at once (each holds LLM concurrency) |
| `AGENT_HTTP_ALLOWLIST` | `["api.github.com","pypi.org"]` | JSON list |

> The ConfigMap is a plain resource (no hash suffix), so editing it does **not** restart pods. Run `kubectl rollout restart` after changes, or convert it to a `configMapGenerator` in base to get hash-triggered rollouts.

## 4. Timing invariants (get these wrong and you get duplicate work)

```
heartbeat_interval_s  <<  claim_idle_ms
shutdown_grace_s      <   terminationGracePeriodSeconds
preStop sleep         <   terminationGracePeriodSeconds   (API)
KEDA lagCount         ≈   AGENT_WORKER_CONCURRENCY
peak LLM calls/pod    ≈   AGENT_WORKER_CONCURRENCY × AGENT_MAX_PARALLEL_AGENTS   (size the LLM server for this)
```
