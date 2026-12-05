# Local troubleshooting

Use this when `make env`, `make run-api`, or `make run-worker` fails on your machine. Cluster incidents (dead-letter queue, slow LLM, pod restarts) are in [OPERATIONS.md](OPERATIONS.md).

Match the error text, then follow that section. Settings come from environment variables prefixed with `AGENT_`, or from a `.env` file in the repo root. Defaults live in `app/config.py`. Redis defaults to `redis://localhost:6379/0`.

## `make: uvx: No such file or directory`

`make env` used to call `uvx` and Poetry. Neither is installed here, and this repo is a plain `pyproject.toml` package. The target now uses the Python that is already on `PATH`:

```bash
make env
source .venv/bin/activate
```

`make` runs each recipe line in a new shell, so it cannot leave the virtualenv activated in your terminal. `source .venv/bin/activate` has to run in the shell where you will start the API and worker.

If `make env` then fails with `Multiple top-level packages discovered`, setuptools is treating `k8s/` as a Python package. `pyproject.toml` must limit discovery to `app`:

```toml
[tool.setuptools.packages.find]
include = ["app*"]
```

## `Connection refused` to `localhost:6379`

The API and the worker both call Redis during startup (`ensure_group()`). If nothing accepts connections on `localhost:6379`, uvicorn logs `Application startup failed` and exits. A healthy process that cannot reach Redis would fail `/readyz` later; this failure happens before the server is listening.

Check what is actually bound:

```bash
ss -ltn | awk 'NR==1 || /:6379/'
docker ps --format 'table {{.Names}}\t{{.Ports}}'
```

A container can own port 6379 on a Docker bridge address such as `172.19.0.1` while `127.0.0.1:6379` still refuses connections. `localhost` does not reach that bridge address.

Start a Redis that is published on loopback, then confirm it answers:

```bash
docker run -d --name agentflow-redis -p 127.0.0.1:6379:6379 \
  redis:7.2-alpine redis-server --appendonly yes
.venv/bin/python -c "import redis; print(redis.Redis.from_url('redis://localhost:6379/0').ping())"
```

`True` means the host can reach it. Run `make run-api` again.

`docker compose up` also starts Redis, and it starts its own API and worker containers on port 8000. Use that when you want the whole stack in Docker. Use the loopback container above when you want `make run-api` and `make run-worker` on the host. Do not run both on port 8000 at the same time.

## `Bind for 172.19.0.1:6379 failed: port is already allocated`

`docker compose up` publishes Redis with `6379:6379`, which tries every host address. Another container (often a local k3s Redis) already owns `172.19.0.1:6379`, so the agentflow Redis container never starts. The API and workers inside Compose talk to Redis over the Compose network; they do not need that bridge address.

`docker-compose.yml` publishes Redis on loopback only: `127.0.0.1:6379:6379`. That leaves `172.19.0.1:6379` alone. Stop any extra Redis you started for `make run-api` before bringing Compose up, or the loopback port is taken too:

```bash
docker rm -f agentflow-redis
docker compose up --build
```

Stop the host `make run-api` process first if Compose then fails to bind port 8000.

## API is up, but the run never finishes

`POST /v1/runs` only validates the task, stores it, and enqueues it. It returns `202` with `"status": "queued"`. A separate worker process claims the job. If you only started the API, the run stays queued.

```bash
# terminal 1
make run-api
# terminal 2, same virtualenv
make run-worker
```

Check progress:

```bash
curl -s localhost:8000/v1/runs/<run_id> | jq '{status, current_node, error}'
curl -s localhost:8000/healthz    # process is up; does not check Redis
curl -s localhost:8000/readyz     # 200 only if Redis answers within 1s
```

## `listen tcp 127.0.0.1:11434: bind: address already in use`

`ollama serve` is trying to start a second server. The message about generating `~/.ollama/id_ed25519` is only the CLI creating its key; the failure is the port.

Check the existing server:

```bash
systemctl is-active ollama
curl -s localhost:11434/api/tags | jq -r '.models[].name'
```

If that returns `active` and a model list, leave the service running and do not start another `ollama serve`. Point AgentFlow at it. The default model in `app/config.py` is `qwen3:8b`. Use a name from `ollama list` if that tag is not installed:

```bash
export AGENT_LLM_PROVIDER=openai
export AGENT_LLM_BASE_URL=http://localhost:11434/v1
export AGENT_LLM_MODEL=qwen3:4b
```

Restart the API and worker after changing those variables so they pick up the new settings.

## `ModuleNotFoundError` for `app` or `uvicorn`

The command is using a Python that does not have this project installed. Activate the environment created by `make env`, or call its binaries directly:

```bash
source .venv/bin/activate
which uvicorn python    # both paths should be under .venv/bin
```

## `401 invalid or missing X-API-Key`

`AGENT_API_KEY` is set (often from `.env`). Send the same value on each request:

```bash
curl -XPOST localhost:8000/v1/runs \
  -H 'content-type: application/json' \
  -H "X-API-Key: $AGENT_API_KEY" \
  -d '{"task":"What is (125*4)-17?"}'
```

Leave `AGENT_API_KEY` empty for local use with no auth header. Tests do not need Redis or an API key: `make test`.
