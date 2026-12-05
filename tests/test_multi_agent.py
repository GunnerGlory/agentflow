import asyncio
import json
import time

from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings
from app.llm import LLMError, LLMResponse, MockLLM
from app.state import RunStatus
from app.tools import build_registry


async def _run(store, make_worker, task, llm=None):
    state, _ = await store.create_run(task, {}, None, workflow="multi")
    jobs = await store.read_jobs("w1", 10, 100)
    await make_worker(llm).process(*jobs[0])
    return await store.get(state.run_id)


async def test_multi_agent_run_completes(store, make_worker):
    done = await _run(store, make_worker, "What is (125*4)-17? Also explain the arps decline model.")
    assert done.status == RunStatus.COMPLETED
    assert done.workflow == "multi"
    assert "483" in done.final_answer
    agents = [o.agent for o in done.agent_outputs]
    assert agents == ["researcher", "analyst", "writer"]   # parallel batch, then writer
    assert done.handoffs == 3                               # dispatch, dispatch, finish
    assert "Arps" in done.agent_outputs[0].output           # researcher used search_kb


class SlowSpecialists(MockLLM):
    """Each specialist call sleeps; if they run in parallel total time ~= one sleep."""
    async def complete(self, system, messages):
        if "ROLE: specialist:researcher" in system or "ROLE: specialist:analyst" in system:
            await asyncio.sleep(0.2)
        return await super().complete(system, messages)


async def test_specialists_run_in_parallel(store, make_worker):
    t0 = time.perf_counter()
    done = await _run(store, make_worker, "What is 6*7?", SlowSpecialists())
    elapsed = time.perf_counter() - t0
    assert done.status == RunStatus.COMPLETED
    # researcher + analyst each make 2 LLM calls of 0.2s: serial ≈ 0.8s, parallel ≈ 0.4s
    assert elapsed < 0.7, elapsed


def test_tool_scoping_is_least_privilege():
    from app.agents import Workflow
    from app.multi_agent import MultiAgentWorkflow

    s = Settings()
    tools = build_registry(s)
    mw = MultiAgentWorkflow(Workflow(MockLLM(), tools, s), tools, s)
    assert mw.team["analyst"][1].names() == ["calculator"]
    assert mw.team["writer"][1].names() == []
    assert "http_get" not in mw.team["analyst"][1].names()


class RogueAnalyst(MockLLM):
    """Analyst tries to use a tool it was not granted."""
    async def complete(self, system, messages):
        if "ROLE: specialist:analyst" in system and "OBSERVATION" not in messages[-1]["content"]:
            return LLMResponse(json.dumps({"action": "tool", "tool": "http_get",
                                           "args": {"url": "https://api.github.com"}}), 5, 5)
        return await super().complete(system, messages)


async def test_specialist_cannot_use_unassigned_tool(store, make_worker):
    done = await _run(store, make_worker, "What is 2+3?", RogueAnalyst())
    analyst = next(o for o in done.agent_outputs if o.agent == "analyst")
    assert "Unknown tool 'http_get'" in analyst.output


class BadRouter(MockLLM):
    """Supervisor keeps dispatching a non-existent agent."""
    async def complete(self, system, messages):
        if "ROLE: supervisor" in system:
            return LLMResponse(json.dumps({"action": "dispatch",
                                           "assignments": [{"agent": "hacker", "instruction": "x"}]}), 5, 5)
        return await super().complete(system, messages)


async def test_bad_routing_is_bounded_and_fed_back(store, make_worker, settings):
    done = await _run(store, make_worker, "anything", BadRouter())
    assert done.status == RunStatus.COMPLETED
    assert done.handoffs == settings.max_handoffs
    assert any("Unknown agent 'hacker'" in o.output for o in done.agent_outputs)


class FlakySpecialist(MockLLM):
    def __init__(self):
        self.failed = False

    async def complete(self, system, messages):
        if "ROLE: specialist:writer" in system and not self.failed:
            self.failed = True
            raise LLMError("503")
        return await super().complete(system, messages)


async def test_multi_agent_resumes_after_transient_failure(store, make_worker):
    state, _ = await store.create_run("What is 9*9?", {}, None, workflow="multi")
    jobs = await store.read_jobs("w1", 10, 100)
    await make_worker(FlakySpecialist()).process(*jobs[0])
    mid = await store.get(state.run_id)
    assert mid.status == RunStatus.RUNNING and mid.current_node == "specialists"
    assert [o.agent for o in mid.agent_outputs] == ["researcher", "analyst"]  # first batch kept

    await asyncio.sleep(0.1)
    reclaimed = await store.claim_stale("w2", 10)
    await make_worker(consumer="w2").process(*reclaimed[0])
    done = await store.get(state.run_id)
    assert done.status == RunStatus.COMPLETED and "81" in done.final_answer
    assert [o.agent for o in done.agent_outputs] == ["researcher", "analyst", "writer"]  # no rework


def test_api_accepts_workflow_choice():
    app = create_app(redis=FakeAsyncRedis(decode_responses=True), settings=Settings())
    with TestClient(app) as c:
        r = c.post("/v1/runs", json={"task": "hi", "workflow": "multi"})
        assert r.status_code == 202 and r.json()["workflow"] == "multi"
        assert c.post("/v1/runs", json={"task": "hi", "workflow": "swarm"}).status_code == 422
