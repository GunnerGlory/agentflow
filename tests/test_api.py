from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings


def make_client(**kw):
    app = create_app(redis=FakeAsyncRedis(decode_responses=True), settings=Settings(**kw))
    return TestClient(app)


def test_create_get_cancel_flow():
    with make_client() as c:
        assert c.get("/healthz").status_code == 200
        assert c.get("/readyz").status_code == 200

        r = c.post("/v1/runs", json={"task": "What is 2+2?"}, headers={"Idempotency-Key": "abc"})
        assert r.status_code == 202
        run_id = r.json()["run_id"]
        assert r.headers["Location"] == f"/v1/runs/{run_id}"

        again = c.post("/v1/runs", json={"task": "What is 2+2?"}, headers={"Idempotency-Key": "abc"})
        assert again.json() == {"run_id": run_id, "workflow": "single", "status": "queued", "created": False}

        assert c.get(f"/v1/runs/{run_id}").json()["status"] == "queued"
        assert c.get("/v1/queue").json()["depth"] == 1
        assert c.post(f"/v1/runs/{run_id}/cancel").status_code == 202
        assert c.get("/v1/runs/nope").status_code == 404
        assert "agent_runs_submitted_total" in c.get("/metrics").text


def test_validation_and_auth():
    with make_client(api_key="s3cret") as c:
        assert c.post("/v1/runs", json={"task": "x"}).status_code == 401
        h = {"X-API-Key": "s3cret"}
        assert c.post("/v1/runs", json={"task": ""}, headers=h).status_code == 422
        assert c.post("/v1/runs", json={"task": "ok"}, headers=h).status_code == 202
