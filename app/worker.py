"""Queue consumer. Run with: python -m app.worker

Delivery semantics: AT-LEAST-ONCE.
  * A job is ACKed only after the run reaches a terminal state.
  * If the pod dies mid-run, the message stays in the consumer group's
    Pending Entries List; another worker reclaims it via XAUTOCLAIM after
    claim_idle_ms and resumes from the last checkpointed node.
  * While a run is alive, a heartbeat keeps its message "fresh" so it is not
    stolen by a peer.
  * After max_attempts deliveries, the job is dead-lettered (poison-pill guard).
Because delivery can repeat, nodes should be idempotent or side-effect-free;
external side effects should use idempotency keys (run_id + node + step).
"""
import asyncio
import logging
import os
import signal
import socket
import time
from pathlib import Path

from prometheus_client import start_http_server
from redis.asyncio import Redis

from .agents import BudgetExceeded
from .config import Settings, get_settings
from .graph import Graph, GraphError
from .llm import LLMError, build_llm
from .logging_setup import run_id_var, setup_logging
from .metrics import DEAD_LETTERED, REDELIVERIES, RUN_DURATION, RUNS_FINISHED, RUNS_INFLIGHT
from .state import RunStatus
from .store import RunStore
from .tools import build_registry
from .workflows import build_graphs

log = logging.getLogger("worker")


class Worker:
    def __init__(self, store: RunStore, graphs: dict[str, Graph], s: Settings, consumer: str | None = None):
        self.store, self.graphs, self.s = store, graphs, s
        self.consumer = consumer or f"{socket.gethostname()}-{os.getpid()}"
        self.sem = asyncio.Semaphore(s.worker_concurrency)
        self.stopping = asyncio.Event()
        self.inflight: set[asyncio.Task] = set()

    # ------------------------------------------------------------ main loop
    async def run_forever(self) -> None:
        await self.store.ensure_group()
        log.info("worker started", extra={"status": self.consumer})
        while not self.stopping.is_set():
            self._touch_liveness()
            free = self.s.worker_concurrency - len(self.inflight)
            if free <= 0:
                await asyncio.sleep(0.2)
                continue
            jobs = await self.store.claim_stale(self.consumer, free)
            if jobs:
                REDELIVERIES.inc(len(jobs))
            else:
                jobs = await self.store.read_jobs(self.consumer, free, block_ms=2000)
            for msg_id, run_id in jobs:
                t = asyncio.create_task(self._guarded(msg_id, run_id))
                self.inflight.add(t)
                t.add_done_callback(self.inflight.discard)
        await self._drain()

    async def _drain(self) -> None:
        """On SIGTERM: stop taking work, give in-flight runs a grace period.
        Anything not finished stays un-ACKed and will be resumed by another pod."""
        if self.inflight:
            log.info(f"draining {len(self.inflight)} in-flight runs")
            _, pending = await asyncio.wait(self.inflight, timeout=self.s.shutdown_grace_s)
            for t in pending:
                t.cancel()
        log.info("worker stopped")

    def _touch_liveness(self) -> None:
        try:
            Path(self.s.liveness_file).touch()
        except OSError:
            pass

    # ------------------------------------------------------------ one job
    async def _guarded(self, msg_id: str, run_id: str) -> None:
        async with self.sem:
            hb = asyncio.create_task(self._heartbeat(msg_id))
            try:
                await self.process(msg_id, run_id)
            finally:
                hb.cancel()

    async def _heartbeat(self, msg_id: str) -> None:
        while True:
            await asyncio.sleep(self.s.heartbeat_interval_s)
            try:
                await self.store.heartbeat(self.consumer, msg_id)
            except Exception:
                log.warning("heartbeat failed")

    async def process(self, msg_id: str, run_id: str) -> None:
        run_id_var.set(run_id)
        state = await self.store.get(run_id)
        if state is None:
            await self.store.ack(msg_id)  # expired / unknown: nothing to do
            return
        if state.status.terminal:
            await self.store.ack(msg_id)  # duplicate delivery of a finished run
            return

        state.attempts += 1
        if state.attempts > self.s.max_attempts:
            state.status, state.error = RunStatus.FAILED, f"dead-lettered after {self.s.max_attempts} attempts"
            await self._finish(state, msg_id)
            await self.store.dead_letter(msg_id, run_id, state.error)
            DEAD_LETTERED.inc()
            return

        graph = self.graphs.get(state.workflow)
        if graph is None:
            state.status, state.error = RunStatus.FAILED, f"unknown workflow '{state.workflow}'"
            await self._finish(state, msg_id)
            return

        state.status = RunStatus.RUNNING
        state.started_at = state.started_at or time.time()
        await self.store.save(state)
        await self.store.append_event(run_id, "running", {"attempt": state.attempts, "workflow": state.workflow})
        RUNS_INFLIGHT.inc()
        try:
            state = await asyncio.wait_for(
                graph.run(
                    state,
                    checkpoint=self.store.save,
                    is_cancelled=lambda: self.store.is_cancelled(run_id),
                    on_event=lambda k, d: self.store.append_event(run_id, k, d),
                    max_steps=self.s.max_graph_steps,
                ),
                timeout=self.s.run_timeout_s,
            )
        except TimeoutError:
            state.status, state.error = RunStatus.FAILED, f"run exceeded {self.s.run_timeout_s}s"
        except (GraphError, BudgetExceeded, ValueError) as e:
            # Deterministic failures: retrying won't help, fail fast.
            state.status, state.error = RunStatus.FAILED, f"{type(e).__name__}: {e}"
        except (LLMError, ConnectionError) as e:
            # Transient infra failure: checkpoint is saved; leave un-ACKed for redelivery.
            log.warning(f"transient failure, will be redelivered: {e}")
            state.error = str(e)
            await self.store.save(state)
            await self.store.append_event(run_id, "retrying", {"error": str(e)})
            return
        except asyncio.CancelledError:
            log.warning("run interrupted by shutdown; will resume elsewhere")
            raise
        finally:
            RUNS_INFLIGHT.dec()
        await self._finish(state, msg_id)

    async def _finish(self, state, msg_id: str) -> None:
        state.finished_at = time.time()
        if not state.status.terminal:
            state.status = RunStatus.FAILED
        await self.store.save(state)
        await self.store.append_event(state.run_id, state.status.value,
                                      {"error": state.error, "answer": state.final_answer})
        RUNS_FINISHED.labels(state.status.value).inc()
        if state.started_at:
            RUN_DURATION.observe(state.finished_at - state.started_at)
        await self.store.ack(msg_id)
        log.info("run finished", extra={"status": state.status.value})


def build_worker(redis: Redis, s: Settings) -> Worker:
    store = RunStore(redis, s)
    return Worker(store, build_graphs(build_llm(s), build_registry(s), s), s)


async def main() -> None:
    s = get_settings()
    setup_logging(s.log_level)
    start_http_server(s.metrics_port)
    redis = Redis.from_url(s.redis_url, decode_responses=True, health_check_interval=30)
    worker = build_worker(redis, s)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.stopping.set)
    try:
        await worker.run_forever()
    finally:
        await redis.aclose()


if __name__ == "__main__":
    asyncio.run(main())
