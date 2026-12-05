import json

from app.llm import LLMResponse, MockLLM, parse_json
from app.state import RunStatus


def test_parse_json_handles_think_and_fences():
    txt = '<think>hmm</think>\n```json\n{"plan": ["a"]}\n```'
    assert parse_json(txt) == {"plan": ["a"]}


async def test_end_to_end_run_completes(store, make_worker):
    state, created = await store.create_run("What is (12*7)+5?", {}, None)
    assert created
    w = make_worker()
    jobs = await store.read_jobs("w1", 10, 100)
    await w.process(*jobs[0])

    done = await store.get(state.run_id)
    assert done.status == RunStatus.COMPLETED
    assert "89" in done.final_answer
    assert done.tool_calls == 1
    assert done.current_node == "__end__"
    assert await store.queue_depth() == 0  # ACKed

    kinds = [e["kind"] for e in await store.events(state.run_id)]
    assert kinds[0] == "queued" and kinds[-1] == "completed"


async def test_idempotency_key_dedupes(store):
    a, c1 = await store.create_run("t", {}, "key-1")
    b, c2 = await store.create_run("t", {}, "key-1")
    assert a.run_id == b.run_id and c1 and not c2


async def test_cancel_before_start(store, make_worker):
    state, _ = await store.create_run("What is 1+1?", {}, None)
    await store.request_cancel(state.run_id)
    jobs = await store.read_jobs("w1", 10, 100)
    await make_worker().process(*jobs[0])
    assert (await store.get(state.run_id)).status == RunStatus.CANCELLED


class FlakyLLM(MockLLM):
    """Fails on the critic call the first time -> simulates an outage mid-run."""
    def __init__(self):
        self.failed = False

    async def complete(self, system, messages):
        from app.llm import LLMError
        if "ROLE: critic" in system and not self.failed:
            self.failed = True
            raise LLMError("503 from model server")
        return await super().complete(system, messages)


async def test_transient_failure_resumes_from_checkpoint(store, make_worker):
    import asyncio
    state, _ = await store.create_run("What is 3*3?", {}, None)
    w1 = make_worker(FlakyLLM(), consumer="w1")
    jobs = await store.read_jobs("w1", 10, 100)
    await w1.process(*jobs[0])

    mid = await store.get(state.run_id)
    assert mid.status == RunStatus.RUNNING
    assert mid.current_node == "critic"          # checkpoint survived
    assert len(mid.step_results) == 2            # executor work not lost

    await asyncio.sleep(0.1)                     # > claim_idle_ms
    w2 = make_worker(consumer="w2")
    reclaimed = await store.claim_stale("w2", 10)
    assert reclaimed and reclaimed[0][1] == state.run_id
    await w2.process(*reclaimed[0])

    done = await store.get(state.run_id)
    assert done.status == RunStatus.COMPLETED
    assert done.attempts == 2
    assert len(done.step_results) == 2           # planner/executor were NOT re-run


async def test_poison_job_dead_lettered(store, make_worker, settings):
    state, _ = await store.create_run("x", {}, None)
    state.attempts = settings.max_attempts
    await store.save(state)
    jobs = await store.read_jobs("w1", 10, 100)
    await make_worker().process(*jobs[0])
    assert (await store.get(state.run_id)).status == RunStatus.FAILED
    assert await store.r.xlen(settings.dlq_stream_name) == 1


class LoopingLLM(MockLLM):
    async def complete(self, system, messages):
        if "ROLE: executor" in system:
            return LLMResponse(json.dumps({"action": "tool", "tool": "calculator", "args": {"expression": "1+1"}}), 10, 10)
        return await super().complete(system, messages)


async def test_react_loop_is_bounded(store, make_worker, settings):
    state, _ = await store.create_run("loop forever", {}, None)
    jobs = await store.read_jobs("w1", 10, 100)
    await make_worker(LoopingLLM()).process(*jobs[0])
    done = await store.get(state.run_id)
    assert done.status == RunStatus.COMPLETED
    assert done.tool_calls == settings.max_react_iterations * len(done.plan)
