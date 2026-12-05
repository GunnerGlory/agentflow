"""Registry of available workflows. A run picks one by name (RunState.workflow)."""
from .agents import Workflow
from .config import Settings
from .graph import Graph
from .llm import LLMClient
from .multi_agent import MultiAgentWorkflow
from .tools import ToolRegistry

WORKFLOWS = ("single", "multi")


def build_graphs(llm: LLMClient, tools: ToolRegistry, s: Settings) -> dict[str, Graph]:
    base = Workflow(llm, tools, s)
    return {
        "single": base.build(),                                  # plan -> ReAct execute -> critique
        "multi": MultiAgentWorkflow(base, tools, s).build(),     # supervisor + parallel specialists
    }
