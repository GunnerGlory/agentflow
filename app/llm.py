"""LLM provider abstraction.

Agents depend on the `LLMClient` protocol, never on a vendor SDK. That lets the
same workflow run against:
  * an on-prem OpenAI-compatible server (Ollama, vLLM, TGI, LM Studio)
  * Anthropic's Messages API
  * a deterministic MockLLM (tests, CI, local dev without a GPU)

We prompt for JSON rather than relying on native function-calling because
JSON-in-prompt works across every model, including small local ones.
"""
import asyncio
import json
import logging
import random
import re
import time
from dataclasses import dataclass
from typing import Protocol

import httpx

from .config import Settings
from .metrics import LLM_ERRORS, LLM_LATENCY, LLM_TOKENS

log = logging.getLogger(__name__)


class LLMError(Exception):
    """Non-retryable (or retries exhausted) LLM failure."""


@dataclass
class LLMResponse:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0


class LLMClient(Protocol):
    provider: str

    async def complete(self, system: str, messages: list[dict]) -> LLMResponse: ...


RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}


async def _with_retries(provider: str, max_retries: int, fn):
    """Exponential backoff with full jitter; only retries transient failures."""
    for attempt in range(max_retries + 1):
        start = time.perf_counter()
        try:
            result = await fn()
            LLM_LATENCY.labels(provider).observe(time.perf_counter() - start)
            LLM_TOKENS.labels("input").inc(result.input_tokens)
            LLM_TOKENS.labels("output").inc(result.output_tokens)
            return result
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            LLM_ERRORS.labels(provider, f"http_{code}").inc()
            if code not in RETRYABLE_STATUS or attempt == max_retries:
                raise LLMError(f"{provider} HTTP {code}: {e.response.text[:300]}") from e
        except (httpx.TimeoutException, httpx.TransportError) as e:
            LLM_ERRORS.labels(provider, type(e).__name__).inc()
            if attempt == max_retries:
                raise LLMError(f"{provider} transport error: {e}") from e
        delay = random.uniform(0, min(30, 2 ** attempt))
        log.warning("llm call failed, retrying", extra={"attempt": attempt + 1})
        await asyncio.sleep(delay)
    raise LLMError("unreachable")


class OpenAICompatibleClient:
    """Works with Ollama (/v1), vLLM, TGI, OpenAI, Azure OpenAI, etc."""

    provider = "openai"

    def __init__(self, s: Settings):
        self.s = s
        headers = {"Authorization": f"Bearer {s.llm_api_key}"} if s.llm_api_key else {}
        self.http = httpx.AsyncClient(base_url=s.llm_base_url, timeout=s.llm_timeout_s, headers=headers)

    async def complete(self, system: str, messages: list[dict]) -> LLMResponse:
        async def call():
            r = await self.http.post("/chat/completions", json={
                "model": self.s.llm_model,
                "temperature": self.s.llm_temperature,
                "messages": [{"role": "system", "content": system}, *messages],
                "response_format": {"type": "json_object"},
            })
            r.raise_for_status()
            data = r.json()
            usage = data.get("usage") or {}
            return LLMResponse(
                text=data["choices"][0]["message"]["content"],
                input_tokens=usage.get("prompt_tokens", 0),
                output_tokens=usage.get("completion_tokens", 0),
            )
        return await _with_retries(self.provider, self.s.llm_max_retries, call)


class AnthropicClient:
    provider = "anthropic"

    def __init__(self, s: Settings):
        self.s = s
        self.http = httpx.AsyncClient(
            base_url="https://api.anthropic.com", timeout=s.llm_timeout_s,
            headers={"x-api-key": s.llm_api_key, "anthropic-version": "2023-06-01"},
        )

    async def complete(self, system: str, messages: list[dict]) -> LLMResponse:
        async def call():
            r = await self.http.post("/v1/messages", json={
                "model": self.s.llm_model,
                "max_tokens": 2048,
                "temperature": self.s.llm_temperature,
                "system": system,
                "messages": messages,
            })
            r.raise_for_status()
            data = r.json()
            text = "".join(b.get("text", "") for b in data["content"] if b["type"] == "text")
            usage = data.get("usage") or {}
            return LLMResponse(text, usage.get("input_tokens", 0), usage.get("output_tokens", 0))
        return await _with_retries(self.provider, self.s.llm_max_retries, call)


class MockLLM:
    """Deterministic, rule-based stand-in so the whole system is testable offline."""

    provider = "mock"

    async def complete(self, system: str, messages: list[dict]) -> LLMResponse:
        last = messages[-1]["content"] if messages else ""
        if "ROLE: planner" in system:
            out = {"plan": ["Compute the numeric part of the task", "Summarise the result for the user"]}
        elif "ROLE: executor" in system:
            step = re.search(r"CURRENT STEP: (.*)", messages[0]["content"])
            step = step.group(1) if step else ""
            if "OBSERVATION" not in last and step.startswith("Compute"):
                expr = re.search(r"[\d\.\s\+\-\*/\(\)]{3,}", _task_from(messages)) or None
                out = {"action": "tool", "tool": "calculator",
                       "args": {"expression": (expr.group().strip() if expr else "2+2")}}
            elif "OBSERVATION" in last:
                obs = last.split("OBSERVATION:", 1)[1].strip()
                out = {"action": "finish", "result": f"Calculated value: {obs}"}
            else:
                out = {"action": "finish", "result": "Summary: the computation completed successfully."}
        elif "ROLE: supervisor" in system:
            out = _mock_supervisor(last)
        elif "ROLE: specialist:" in system:
            out = _mock_specialist(re.search(r"ROLE: specialist:(\w+)", system).group(1), messages, last)
        elif "ROLE: critic" in system:
            out = {"verdict": "approve", "feedback": "Looks correct.",
                   "answer": "Done. " + last.split("RESULTS:", 1)[-1].strip()[:400]}
        else:
            out = {"error": "unknown role"}
        text = json.dumps(out)
        return LLMResponse(text, input_tokens=len(system + last) // 4, output_tokens=len(text) // 4)


def _mock_supervisor(board: str) -> dict:
    if "[analyst]" not in board and "[researcher]" not in board:
        return {"action": "dispatch", "assignments": [
            {"agent": "researcher", "instruction": "Find background relevant to the task"},
            {"agent": "analyst", "instruction": "Compute the numeric part of the task"},
        ]}
    if "[writer]" not in board:
        return {"action": "dispatch", "assignments": [
            {"agent": "writer", "instruction": "Write the final answer from the team's findings"}]}
    writer = [ln for ln in board.splitlines() if ln.startswith("[writer]")][-1]
    return {"action": "finish", "answer": writer.split("-> ", 1)[-1]}


def _mock_specialist(name: str, messages: list[dict], last: str) -> dict:
    task = _task_from(messages)
    observed = "OBSERVATION" in last
    if name == "analyst":
        if not observed:
            expr = re.search(r"[\d\.\s\+\-\*/\(\)]{3,}", task.split("YOUR ASSIGNMENT")[0])
            return {"action": "tool", "tool": "calculator", "args": {"expression": expr.group().strip() if expr else "2+2"}}
        return {"action": "finish", "result": f"Calculated value: {last.split('OBSERVATION:', 1)[1].strip()}"}
    if name == "researcher":
        if not observed:
            first_line = task.splitlines()[0].removeprefix("TASK:").strip()
            return {"action": "tool", "tool": "search_kb", "args": {"query": first_line}}
        return {"action": "finish", "result": f"Notes: {last.split('OBSERVATION:', 1)[1].strip()[:200]}"}
    board = task.split("TEAM WORK SO FAR:", 1)[-1]
    calc = re.search(r"Calculated value: ([\d\.\-]+)", board)
    return {"action": "finish", "result": f"Final answer: {calc.group(1) if calc else 'see team notes'}."}


def _task_from(messages: list[dict]) -> str:
    for m in messages:
        if m["content"].startswith("TASK:"):
            return m["content"]
    return messages[0]["content"] if messages else ""


def parse_json(text: str) -> dict:
    """Robustly pull a JSON object out of model output (handles ```json fences, <think> blocks)."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)  # Qwen3 / DeepSeek reasoning
    text = re.sub(r"```(?:json)?", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as err:
        m = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not m:
            raise ValueError(f"no JSON object in model output: {text[:200]!r}") from err
        return json.loads(m.group())


def build_llm(s: Settings) -> LLMClient:
    match s.llm_provider:
        case "openai":
            return OpenAICompatibleClient(s)
        case "anthropic":
            return AnthropicClient(s)
        case "mock":
            return MockLLM()
    raise ValueError(f"unknown llm_provider {s.llm_provider!r}")
