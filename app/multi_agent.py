"""Multi-agent option: a SUPERVISOR coordinating SPECIALIST agents.

                    +------------+   dispatch 1..N in parallel   +-------------------------+
     task  ------>  | supervisor | ----------------------------> | specialists (fan-out)   |
                    |  (router)  | <---------------------------- |  researcher | analyst | |
                    +------------+   results on shared blackboard|  writer  ...            |
                          | finish                               +-------------------------+
                          v
                     +----------+
                     | finalize | --> END

Key properties (the things to say in an interview):
  * Specialists are DATA (AgentSpec), not code: name, persona, tool allow-list.
    Adding an agent = adding a spec. They could be loaded from YAML/DB.
  * Least privilege: each specialist gets only its own tool subset. The writer has
    no tools at all, so it can't make network calls even if prompt-injected.
  * Shared state = a "blackboard" (state.agent_outputs) every agent can read.
    Agents never call each other directly; the supervisor owns control flow.
  * Fan-out / fan-in: independent assignments run concurrently (asyncio.gather),
    capped by max_parallel_agents. The whole batch is one graph node, so it is
    checkpointed atomically (a crash mid-batch re-runs the batch, not the run).
  * Bounded: max_handoffs supervisor decisions, plus every single-agent guardrail
    (ReAct iterations per specialist, token budget, graph steps, wall clock).
  * Reuses the same engine, checkpointing, queue, retries, and K8s deployment as
    the single-agent workflow. The workflow is chosen per run ("workflow": "multi").
"""
import asyncio
import logging
from dataclasses import dataclass, field

from .agents import Workflow
from .config import Settings
from .graph import END, Graph
from .metrics import AGENT_DISPATCHES
from .state import AgentOutput, Assignment, RunState
from .tools import ToolRegistry

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentSpec:
    name: str
    description: str  # what the supervisor sees when deciding who to dispatch
    persona: str      # the specialist's own system-prompt persona
    tools: list[str] = field(default_factory=list)


DEFAULT_TEAM: list[AgentSpec] = [
    AgentSpec(
        "researcher",
        "Finds facts and background. Can search the knowledge base and allow-listed web APIs.",
        "You are a meticulous researcher. Gather facts with your tools and say which tool each fact came from.",
        ["search_kb", "http_get"],
    ),
    AgentSpec(
        "analyst",
        "Does quantitative work: exact arithmetic, formulas, numeric sanity checks.",
        "You are a quantitative analyst. Never do arithmetic in your head; always use the calculator.",
        ["calculator"],
    ),
    AgentSpec(
        "writer",
        "Writes the final user-facing answer from the team's findings. Has no tools.",
        "You are a concise technical writer. Synthesize teammates' findings into a clear answer. Never invent facts.",
        [],
    ),
]

SUPERVISOR_SYSTEM = """ROLE: supervisor
You coordinate a team of specialist agents to complete the user's task.
Team:
{team}
Each turn, either dispatch work or finish. Dispatch up to {max_parallel} agents AT ONCE when their
sub-tasks are independent (they run in parallel). Give each a specific instruction.
Respond ONLY with JSON, one of:
  {{"action": "dispatch", "assignments": [{{"agent": "<name>", "instruction": "<specific sub-task>"}}]}}
  {{"action": "finish", "answer": "<final answer for the user>"}}
Finish as soon as the team's work fully answers the task."""

SPECIALIST_SYSTEM = """ROLE: specialist:{name}
{persona}
Available tools:
{tools}
Respond ONLY with JSON, one of:
  {{"action": "tool", "tool": "<name>", "args": {{...}}}}
  {{"action": "finish", "result": "<your findings>"}}
Never invent tool outputs; wait for the OBSERVATION."""


def render_board(state: RunState) -> str:
    return "\n".join(f"[{o.agent}] ({o.instruction}) -> {o.output}" for o in state.agent_outputs) or "(nothing yet)"


class MultiAgentWorkflow:
    def __init__(self, base: Workflow, tools: ToolRegistry, s: Settings, team: list[AgentSpec] | None = None):
        self.base, self.s = base, s  # base supplies _ask (budget, JSON repair) and react (bounded loop)
        team = team or DEFAULT_TEAM
        self.team = {spec.name: (spec, tools.subset(spec.tools)) for spec in team}

    # ------------------------------------------------------------ nodes
    async def supervisor(self, state: RunState) -> RunState:
        if state.handoffs >= self.s.max_handoffs:
            log.warning("handoff limit reached; finishing with best available answer")
            state.final_answer = self._fallback_answer(state)
            state.pending = []
            return state

        team_desc = "\n".join(f"- {spec.name}: {spec.description}" for spec, _ in self.team.values())
        out = await self.base._ask(
            state,
            SUPERVISOR_SYSTEM.format(team=team_desc, max_parallel=self.s.max_parallel_agents),
            [{"role": "user", "content": f"TASK: {state.task}\nTEAM WORK SO FAR:\n{render_board(state)}"}],
        )
        state.handoffs += 1

        if out.get("action") == "finish":
            state.final_answer = str(out.get("answer") or self._fallback_answer(state))
            state.pending = []
            return state

        valid: list[Assignment] = []
        for a in (out.get("assignments") or [])[: self.s.max_parallel_agents]:
            name = str(a.get("agent", "")) if isinstance(a, dict) else ""
            if name in self.team:
                valid.append(Assignment(agent=name, instruction=str(a.get("instruction", state.task))))
            else:
                # Feed the mistake back via the blackboard so the supervisor can self-correct.
                state.agent_outputs.append(AgentOutput(
                    agent="system", instruction="routing",
                    output=f"Unknown agent '{name}'. Valid agents: {sorted(self.team)}"))
        state.pending = valid
        return state

    async def specialists(self, state: RunState) -> RunState:
        board = render_board(state)  # snapshot: parallel agents all see the same context

        async def run_one(a: Assignment) -> AgentOutput:
            spec, tools = self.team[a.agent]
            result, calls = await self.base.react(
                state,
                SPECIALIST_SYSTEM.format(name=spec.name, persona=spec.persona, tools=tools.describe()),
                f"TASK: {state.task}\nYOUR ASSIGNMENT: {a.instruction}\nTEAM WORK SO FAR:\n{board}",
                tools,
            )
            return AgentOutput(agent=a.agent, instruction=a.instruction, output=result, tool_calls=calls)

        # Fan-out. return_exceptions=True lets every sibling finish (no half-cancelled work),
        # then we re-raise the first error so the worker's transient/deterministic
        # classification (LLMError -> redeliver, BudgetExceeded -> fail) still applies.
        results = await asyncio.gather(*(run_one(a) for a in state.pending), return_exceptions=True)
        for a, r in zip(state.pending, results, strict=True):
            AGENT_DISPATCHES.labels(a.agent, str(not isinstance(r, BaseException)).lower()).inc()
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors:
            raise errors[0]
        state.agent_outputs.extend(results)  # fan-in, in assignment order (deterministic)
        state.pending = []
        return state

    # ------------------------------------------------------------ helpers / routing
    @staticmethod
    def _fallback_answer(state: RunState) -> str:
        writer = [o.output for o in state.agent_outputs if o.agent == "writer"]
        if writer:
            return writer[-1]
        return "\n".join(f"{o.agent}: {o.output}" for o in state.agent_outputs if o.agent != "system") or "No result."

    @staticmethod
    def _after_supervisor(state: RunState) -> str:
        if state.final_answer is not None:
            return "finalize"
        return "specialists" if state.pending else "supervisor"

    def build(self) -> Graph:
        return (
            Graph(entry="supervisor")
            .add_node("supervisor", self.supervisor, self._after_supervisor)
            .add_node("specialists", self.specialists, "supervisor")
            .add_node("finalize", self.base.finalize, END)
        )
