import pytest
import pytest_asyncio
from fakeredis import FakeAsyncRedis

from app.config import Settings
from app.llm import MockLLM
from app.store import RunStore
from app.tools import build_registry
from app.worker import Worker
from app.workflows import build_graphs


@pytest.fixture
def settings():
    return Settings(llm_provider="mock", claim_idle_ms=50, heartbeat_interval_s=0.05,
                    liveness_file="/tmp/test-alive")


@pytest_asyncio.fixture
async def redis():
    r = FakeAsyncRedis(decode_responses=True)
    yield r
    await r.flushall()
    await r.aclose()


@pytest_asyncio.fixture
async def store(redis, settings):
    st = RunStore(redis, settings)
    await st.ensure_group()
    return st


@pytest.fixture
def make_worker(store, settings):
    def _make(llm=None, consumer="w1"):
        graphs = build_graphs(llm or MockLLM(), build_registry(settings), settings)
        return Worker(store, graphs, settings, consumer=consumer)
    return _make
