"""The run state is the single source of truth for a workflow.

It is serialised to Redis after EVERY graph node (checkpointing), so a run
can resume on a different pod if the worker that owned it dies.
"""
import time
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}


class StepResult(BaseModel):
    step: str
    result: str
    tool_calls: int = 0


class AgentOutput(BaseModel):
    """One specialist's contribution in a multi-agent run (the shared 'blackboard')."""
    agent: str
    instruction: str
    output: str
    tool_calls: int = 0


class Assignment(BaseModel):
    agent: str
    instruction: str


class RunState(BaseModel):
    run_id: str
    task: str
    workflow: str = "single"  # "single" (plan/execute/critique) | "multi" (supervisor + specialists)
    metadata: dict[str, Any] = Field(default_factory=dict)
    status: RunStatus = RunStatus.QUEUED

    # workflow data
    plan: list[str] = Field(default_factory=list)
    step_index: int = 0
    step_results: list[StepResult] = Field(default_factory=list)
    critique: str | None = None
    revisions: int = 0
    final_answer: str | None = None

    # multi-agent data
    pending: list[Assignment] = Field(default_factory=list)       # supervisor's current dispatch
    agent_outputs: list[AgentOutput] = Field(default_factory=list)
    handoffs: int = 0                                              # supervisor decisions so far

    # execution bookkeeping
    current_node: str | None = None  # node to run next; enables resume-from-checkpoint
    graph_steps: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    attempts: int = 0
    error: str | None = None
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens
