"""A minimal, explicit state-machine engine (the same idea as LangGraph's StateGraph).

Why hand-roll it? It's ~80 lines, has no framework lock-in, and every production
property is visible: checkpoint-after-every-node, cancellation, step caps,
per-node metrics. In an interview you can point at exactly where each
guarantee lives.
"""
import logging
import time
from collections.abc import Awaitable, Callable

from .metrics import NODE_DURATION
from .state import RunState, RunStatus

log = logging.getLogger(__name__)
END = "__end__"

Node = Callable[[RunState], Awaitable[RunState]]
Router = Callable[[RunState], str]


class GraphError(Exception):
    pass


class Graph:
    def __init__(self, entry: str):
        self.entry = entry
        self.nodes: dict[str, Node] = {}
        self.routers: dict[str, Router] = {}

    def add_node(self, name: str, fn: Node, router: Router | str) -> "Graph":
        self.nodes[name] = fn
        self.routers[name] = router if callable(router) else (lambda _s, nxt=router: nxt)
        return self

    async def run(
        self,
        state: RunState,
        *,
        checkpoint: Callable[[RunState], Awaitable[None]],
        is_cancelled: Callable[[], Awaitable[bool]],
        on_event: Callable[[str, dict], Awaitable[None]],
        max_steps: int,
    ) -> RunState:
        node = state.current_node or self.entry  # resume where we left off
        while node != END:
            if state.graph_steps >= max_steps:
                raise GraphError(f"exceeded max_graph_steps={max_steps}")
            if await is_cancelled():
                state.status = RunStatus.CANCELLED
                await on_event("cancelled", {"node": node})
                break
            if node not in self.nodes:
                raise GraphError(f"router produced unknown node '{node}'")

            await on_event("node_started", {"node": node})
            t0 = time.perf_counter()
            state = await self.nodes[node](state)
            dt = time.perf_counter() - t0
            NODE_DURATION.labels(node).observe(dt)

            state.graph_steps += 1
            nxt = self.routers[node](state)
            state.current_node = nxt
            state.updated_at = time.time()
            await checkpoint(state)  # durable before we move on
            await on_event("node_finished", {"node": node, "next": nxt, "duration_s": round(dt, 3)})
            log.info("node finished", extra={"node": node, "duration_s": round(dt, 3)})
            node = nxt
        return state
