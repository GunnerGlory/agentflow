"""Centralised, environment-driven configuration (12-factor).

Every setting can be overridden with an env var prefixed AGENT_, e.g.
AGENT_REDIS_URL, AGENT_LLM_PROVIDER. In Kubernetes these come from a
ConfigMap (non-secret) and a Secret (API keys).
"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AGENT_", env_file=".env", extra="ignore")

    # --- infrastructure ---
    redis_url: str = "redis://localhost:6379/0"
    stream_name: str = "agent:runs"
    dlq_stream_name: str = "agent:runs:dlq"
    consumer_group: str = "workers"
    run_ttl_s: int = 7 * 24 * 3600

    # --- LLM ---
    llm_provider: str = "mock"  # mock | openai | anthropic
    llm_base_url: str = "http://localhost:11434/v1"  # Ollama / vLLM / any OpenAI-compatible server
    llm_model: str = "qwen3:8b"
    llm_api_key: str = ""
    llm_timeout_s: float = 120.0
    llm_max_retries: int = 3
    llm_temperature: float = 0.1

    # --- agent guardrails ---
    max_graph_steps: int = 25        # hard cap on node transitions per run
    max_plan_steps: int = 5          # planner may not emit more than this
    max_react_iterations: int = 6    # tool-use iterations per plan step
    max_revisions: int = 2           # critic -> executor loops
    max_tokens_per_run: int = 60_000 # cost guardrail
    run_timeout_s: int = 600
    max_handoffs: int = 6            # multi-agent: supervisor routing decisions per run
    max_parallel_agents: int = 3     # multi-agent: specialists dispatched at once
    max_attempts: int = 3            # redeliveries before dead-lettering

    # --- worker ---
    worker_concurrency: int = 4
    claim_idle_ms: int = 60_000      # pending msgs idle longer than this get reclaimed
    heartbeat_interval_s: float = 15.0
    shutdown_grace_s: float = 90.0
    liveness_file: str = "/tmp/worker-alive"

    # --- tools ---
    http_allowlist: list[str] = ["api.github.com", "pypi.org"]
    tool_timeout_s: float = 20.0

    # --- api / ops ---
    api_key: str = ""  # optional shared-secret auth; front with OIDC at the ingress in prod
    log_level: str = "INFO"
    metrics_port: int = 9000


@lru_cache
def get_settings() -> Settings:
    return Settings()
