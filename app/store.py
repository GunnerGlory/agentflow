"""Redis-backed run store + durable job queue.

Keys
  run:{id}            JSON RunState (checkpoint), TTL run_ttl_s
  run:{id}:events     Stream of progress events (for SSE / audit), capped
  run:{id}:cancel     Cancellation flag
  idem:{key}          Idempotency-Key -> run_id, 24h
  agent:runs          Job stream, consumed by a consumer group (at-least-once)
  agent:runs:dlq      Dead-letter stream for poison jobs
"""
import json
import time
import uuid

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from .config import Settings
from .state import RunState


class RunStore:
    def __init__(self, redis: Redis, s: Settings):
        self.r, self.s = redis, s

    # ------------------------------------------------------------ runs
    async def create_run(self, task: str, metadata: dict, idempotency_key: str | None,
                         workflow: str = "single") -> tuple[RunState, bool]:
        run_id = uuid.uuid4().hex
        if idempotency_key:
            # SET NX makes "create" safe under client retries / double-clicks.
            won = await self.r.set(f"idem:{idempotency_key}", run_id, nx=True, ex=86_400)
            if not won:
                existing = await self.r.get(f"idem:{idempotency_key}")
                state = await self.get(existing)
                if state:
                    return state, False
        state = RunState(run_id=run_id, task=task, metadata=metadata, workflow=workflow)
        await self.save(state)
        await self.append_event(run_id, "queued", {})
        await self.r.xadd(self.s.stream_name, {"run_id": run_id})
        return state, True

    async def get(self, run_id: str) -> RunState | None:
        raw = await self.r.get(f"run:{run_id}")
        return RunState.model_validate_json(raw) if raw else None

    async def save(self, state: RunState) -> None:
        state.updated_at = time.time()
        await self.r.set(f"run:{state.run_id}", state.model_dump_json(), ex=self.s.run_ttl_s)

    async def append_event(self, run_id: str, kind: str, data: dict) -> None:
        key = f"run:{run_id}:events"
        await self.r.xadd(key, {"kind": kind, "data": json.dumps(data), "ts": str(time.time())},
                          maxlen=1000, approximate=True)
        await self.r.expire(key, self.s.run_ttl_s)

    async def events(self, run_id: str, after: str = "0", block_ms: int | None = None) -> list[dict]:
        key = f"run:{run_id}:events"
        if block_ms is None:
            rows = await self.r.xrange(key, min=f"({after}" if after != "0" else "-")
        else:
            res = await self.r.xread({key: after}, block=block_ms, count=100)
            rows = res[0][1] if res else []
        return [{"id": i, "kind": f["kind"], "data": json.loads(f["data"]), "ts": float(f["ts"])} for i, f in rows]

    async def request_cancel(self, run_id: str) -> None:
        await self.r.set(f"run:{run_id}:cancel", "1", ex=self.s.run_ttl_s)

    async def is_cancelled(self, run_id: str) -> bool:
        return bool(await self.r.exists(f"run:{run_id}:cancel"))

    # ------------------------------------------------------------ queue
    async def ensure_group(self) -> None:
        try:
            await self.r.xgroup_create(self.s.stream_name, self.s.consumer_group, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    async def read_jobs(self, consumer: str, count: int, block_ms: int) -> list[tuple[str, str]]:
        res = await self.r.xreadgroup(self.s.consumer_group, consumer, {self.s.stream_name: ">"},
                                      count=count, block=block_ms)
        return [(mid, f["run_id"]) for _, msgs in (res or []) for mid, f in msgs]

    async def claim_stale(self, consumer: str, count: int) -> list[tuple[str, str]]:
        """Take over jobs whose owner died (no ACK and no heartbeat for claim_idle_ms)."""
        res = await self.r.xautoclaim(self.s.stream_name, self.s.consumer_group, consumer,
                                      min_idle_time=self.s.claim_idle_ms, start_id="0-0", count=count)
        msgs = res[1] if res else []
        return [(mid, f["run_id"]) for mid, f in msgs if f]

    async def heartbeat(self, consumer: str, msg_id: str) -> None:
        """XCLAIM to ourselves resets idle time so long runs aren't stolen while alive."""
        await self.r.xclaim(self.s.stream_name, self.s.consumer_group, consumer,
                            min_idle_time=0, message_ids=[msg_id], justid=True)

    async def ack(self, msg_id: str) -> None:
        await self.r.xack(self.s.stream_name, self.s.consumer_group, msg_id)

    async def dead_letter(self, msg_id: str, run_id: str, reason: str) -> None:
        await self.r.xadd(self.s.dlq_stream_name, {"run_id": run_id, "reason": reason[:500]})
        await self.ack(msg_id)

    async def queue_depth(self) -> int:
        """Pending (unacked) + not-yet-delivered — useful for autoscaling/alerts."""
        groups = await self.r.xinfo_groups(self.s.stream_name)
        g = next((g for g in groups if g["name"] == self.s.consumer_group), None)
        if not g:
            return 0
        return int(g.get("pending", 0)) + int(g.get("lag") or 0)

    async def ping(self) -> bool:
        return bool(await self.r.ping())
