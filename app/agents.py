"""Plan -> Execute (ReAct) -> Critique -> Finalize workflow.

          +---------+     +-----------+  more steps
 task --> | planner | --> | executor  | <-----------+
          +---------+     +-----------+ ------------+
                               | all steps done
                               v
                          +---------+  revise (bounded)
                          | critic  | ---------------> executor
                          +---------+
                               | approve
                               v
                          +----------+
                          | finalize | --> END
                          +----------+
"""
import json
import logging

from .config import Settings
from .graph import END, Graph
from .llm import LLMClient, LLMError, parse_json
from .state import RunState, RunStatus, StepResult
from .tools import ToolRegistry

log = logging.getLogger(__name__)


class BudgetExceeded(Exception):
    pass


PLANNER_SYSTEM = """ROLE: planner
You break a user task into a short ordered list of concrete steps (max {max_steps}).
Each step must be achievable with the available tools or plain reasoning.
Available tools:
{tools}
Respond ONLY with JSON: {{"plan": ["step 1", "step 2"]}}"""

EXECUTOR_SYSTEM = """ROLE: executor
You complete ONE step of a plan. You may call tools.
Available tools:
{tools}
Respond ONLY with JSON, one of:
  {{"action": "tool", "tool": "<name>", "args": {{...}}}}
  {{"action": "finish", "result": "<concise result of this step>"}}
Never invent tool outputs; wait for the OBSERVATION."""

CRITIC_SYSTEM = """ROLE: critic
You check whether the step results fully and correctly answer the task.
Respond ONLY with JSON:
  {"verdict": "approve" | "revise", "feedback": "<what is wrong or missing>", "answer": "<final answer for the user if approved>"}"""


class Workflow:
    def __init__(self, llm: LLMClient, tools: ToolRegistry, s: Settings):
        self.llm, self.tools, self.s = llm, tools, s

    # ------------------------------------------------------------ helpers
    async def _ask(self, state: RunState, system: str, messages: list[dict]) -> dict:
        if state.total_tokens > self.s.max_tokens_per_run:
            raise BudgetExceeded(f"token budget {self.s.max_tokens_per_run} exceeded")
        resp = await self.llm.complete(system, messages)
        state.input_tokens += resp.input_tokens
        state.output_tokens += resp.output_tokens
        try:
            return parse_json(resp.text)
        except (ValueError, json.JSONDecodeError):
            # One self-repair attempt: tell the model its output was invalid.
            retry = await self.llm.complete(system, messages + [
                {"role": "assistant", "content": resp.text},
                {"role": "user", "content": "That was not valid JSON. Reply with ONLY the JSON object."},
            ])
            state.input_tokens += retry.input_tokens
            state.output_tokens += retry.output_tokens
            return parse_json(retry.text)

    # ------------------------------------------------------------ nodes
    async def planner(self, state: RunState) -> RunState:
        out = await self._ask(state, PLANNER_SYSTEM.format(
            max_steps=self.s.max_plan_steps, tools=self.tools.describe()),
            [{"role": "user", "content": f"TASK: {state.task}"}])
        plan = [str(p) for p in out.get("plan", []) if str(p).strip()][: self.s.max_plan_steps]
        state.plan = plan or [state.task]  # degrade gracefully to a single step
        state.step_index = 0
        return state

    async def react(self, state: RunState, system: str, user_content: str, tools: ToolRegistry) -> tuple[str, int]:
        """Bounded ReAct loop shared by the single-agent executor and every multi-agent specialist.
        Returns (result, tool_calls_made)."""
        messages = [{"role": "user", "content": user_content}]
        calls = 0
        for _ in range(self.s.max_react_iterations):
            out = await self._ask(state, system, messages)
            if out.get("action") == "finish":
                return str(out.get("result", "")), calls
            if out.get("action") == "tool":
                calls += 1
                state.tool_calls += 1
                tr = await tools.call(str(out.get("tool")), out.get("args") or {})
                messages += [
                    {"role": "assistant", "content": json.dumps(out)},
                    {"role": "user", "content": f"OBSERVATION: {tr.output}"},
                ]
            else:
                messages += [
                    {"role": "assistant", "content": json.dumps(out)},
                    {"role": "user", "content": "Invalid action. Use 'tool' or 'finish'."},
                ]
        return "Step could not be completed within the iteration limit.", calls

    async def executor(self, state: RunState) -> RunState:
        step = state.plan[state.step_index]
        prior = "\n".join(f"- {r.step}: {r.result}" for r in state.step_results) or "(none)"
        result, calls = await self.react(
            state,
            EXECUTOR_SYSTEM.format(tools=self.tools.describe()),
            f"TASK: {state.task}\nCURRENT STEP: {step}\nPRIOR RESULTS:\n{prior}",
            self.tools,
        )
        state.step_results.append(StepResult(step=step, result=result, tool_calls=calls))
        state.step_index += 1
        return state

    async def critic(self, state: RunState) -> RunState:
        results = "\n".join(f"- {r.step}: {r.result}" for r in state.step_results)
        out = await self._ask(state, CRITIC_SYSTEM,
                              [{"role": "user", "content": f"TASK: {state.task}\nRESULTS:\n{results}"}])
        if out.get("verdict") == "revise" and state.revisions < self.s.max_revisions:
            state.revisions += 1
            state.critique = str(out.get("feedback", ""))
            state.plan.append(f"Address reviewer feedback: {state.critique}")
        else:
            state.critique = str(out.get("feedback", ""))
            state.final_answer = str(out.get("answer") or results)
        return state

    async def finalize(self, state: RunState) -> RunState:
        state.status = RunStatus.COMPLETED
        return state

    # ------------------------------------------------------------ routers
    def _after_executor(self, state: RunState) -> str:
        return "executor" if state.step_index < len(state.plan) else "critic"

    def _after_critic(self, state: RunState) -> str:
        return "finalize" if state.final_answer is not None else "executor"

    def build(self) -> Graph:
        return (
            Graph(entry="planner")
            .add_node("planner", self.planner, "executor")
            .add_node("executor", self.executor, self._after_executor)
            .add_node("critic", self.critic, self._after_critic)
            .add_node("finalize", self.finalize, END)
        )


RETRYABLE = (LLMError,)  # infra errors -> leave job pending for redelivery
