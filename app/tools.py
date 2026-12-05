"""Tool registry.

Production concerns handled here (not in the agents):
  * argument validation with Pydantic (LLM output is untrusted input)
  * per-tool timeouts
  * output truncation (protects the context window)
  * egress allow-listing for network tools (SSRF / data-exfil defence)
  * errors returned to the model as observations instead of crashing the run
"""
import ast
import asyncio
import logging
import operator
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field, ValidationError

from .config import Settings
from .metrics import TOOL_CALLS

log = logging.getLogger(__name__)
MAX_OUTPUT_CHARS = 4000


@dataclass
class ToolResult:
    ok: bool
    output: str


@dataclass
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    fn: Callable[[BaseModel], Awaitable[str]]


class ToolRegistry:
    def __init__(self, timeout_s: float = 20.0):
        self._tools: dict[str, Tool] = {}
        self.timeout_s = timeout_s

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def subset(self, names: list[str]) -> "ToolRegistry":
        """Least privilege: each specialist agent only sees the tools it needs."""
        unknown = set(names) - set(self._tools)
        if unknown:
            raise ValueError(f"unknown tools {sorted(unknown)}")
        reg = ToolRegistry(self.timeout_s)
        for n in names:
            reg.register(self._tools[n])
        return reg

    def names(self) -> list[str]:
        return list(self._tools)

    def describe(self) -> str:
        """Rendered into the executor prompt so the model knows what it can call."""
        if not self._tools:
            return "(no tools - answer from the provided context only)"
        lines = []
        for t in self._tools.values():
            schema = t.args_model.model_json_schema().get("properties", {})
            args = ", ".join(f"{k}: {v.get('type', 'any')}" for k, v in schema.items())
            lines.append(f"- {t.name}({args}): {t.description}")
        return "\n".join(lines)

    async def call(self, name: str, raw_args: dict) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            TOOL_CALLS.labels("unknown", "false").inc()
            return ToolResult(False, f"Unknown tool '{name}'. Available: {self.names()}")
        try:
            args = tool.args_model.model_validate(raw_args or {})
            out = await asyncio.wait_for(tool.fn(args), timeout=self.timeout_s)
            TOOL_CALLS.labels(name, "true").inc()
            return ToolResult(True, out[:MAX_OUTPUT_CHARS])
        except ValidationError as e:
            msg = f"Invalid arguments for {name}: {e.errors(include_url=False)}"
        except TimeoutError:
            msg = f"Tool {name} timed out after {self.timeout_s}s"
        except Exception as e:  # tool bugs must not kill the run
            log.exception("tool failed", extra={"tool": name})
            msg = f"Tool {name} failed: {type(e).__name__}: {e}"
        TOOL_CALLS.labels(name, "false").inc()
        return ToolResult(False, msg)


# ---------------------------------------------------------------- calculator
_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
    ast.USub: operator.neg, ast.UAdd: operator.pos, ast.FloorDiv: operator.floordiv,
}


def safe_eval(expr: str) -> float:
    """Evaluate arithmetic WITHOUT eval(): walk the AST and allow only numeric ops."""
    def _ev(node):
        if isinstance(node, ast.Expression):
            return _ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            if isinstance(node.op, ast.Pow) and abs(_ev(node.right)) > 100:
                raise ValueError("exponent too large")
            return _OPS[type(node.op)](_ev(node.left), _ev(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](_ev(node.operand))
        raise ValueError(f"disallowed expression element: {type(node).__name__}")
    return _ev(ast.parse(expr, mode="eval"))


class CalcArgs(BaseModel):
    expression: str = Field(..., max_length=200)


async def calculator(args: CalcArgs) -> str:
    return str(safe_eval(args.expression))


# ---------------------------------------------------------------- http_get
class HttpArgs(BaseModel):
    url: str = Field(..., max_length=500)


def make_http_get(allowlist: list[str]):
    async def http_get(args: HttpArgs) -> str:
        host = urlparse(args.url).hostname or ""
        if urlparse(args.url).scheme != "https" or host not in allowlist:
            raise PermissionError(f"host '{host}' not in allowlist {allowlist} (https only)")
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as c:
            r = await c.get(args.url)
            return f"HTTP {r.status_code}\n{r.text}"
    return http_get


# ---------------------------------------------------------------- knowledge base
KB = {
    "arps decline": "Arps hyperbolic decline: q(t) = qi / (1 + b*Di*t)^(1/b). b=0 exponential, b=1 harmonic.",
    "kubernetes hpa": "HPA scales replicas on CPU/memory or custom metrics; for queue workers prefer KEDA on queue lag.",
    "redis streams": "Redis Streams + consumer groups give at-least-once delivery; un-ACKed messages stay in the PEL and can be reclaimed with XAUTOCLAIM.",
    "react agent": "ReAct interleaves Reasoning and Acting: the model picks a tool, observes the result, and repeats until it can answer.",
}


class SearchArgs(BaseModel):
    query: str = Field(..., max_length=300)


async def search_kb(args: SearchArgs) -> str:
    """Toy keyword retriever. Swap for pgvector/Qdrant/Mongo Atlas Vector Search in real use."""
    q = set(args.query.lower().split())
    scored = sorted(KB.items(), key=lambda kv: -len(q & set(kv[0].split() + kv[1].lower().split())))
    hits = [v for k, v in scored[:2] if q & set(k.split() + v.lower().split())]
    return "\n".join(hits) or "No results."


def build_registry(s: Settings) -> ToolRegistry:
    reg = ToolRegistry(timeout_s=s.tool_timeout_s)
    reg.register(Tool("calculator", "Evaluate an arithmetic expression exactly.", CalcArgs, calculator))
    reg.register(Tool("http_get", "GET an allow-listed HTTPS URL.", HttpArgs, make_http_get(s.http_allowlist)))
    reg.register(Tool("search_kb", "Search the internal knowledge base.", SearchArgs, search_kb))
    return reg
