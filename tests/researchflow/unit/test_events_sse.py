from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError as RedisConnectionError

from tests.researchflow.conftest import AUTH


class BrokenRedis(FakeAsyncRedis):
    """Redis that fails every stream operation, as if the server were down."""

    async def incr(self, *args, **kwargs):
        raise RedisConnectionError("redis down")

    async def xread(self, *args, **kwargs):
        raise RedisConnectionError("redis down")

    async def xrange(self, *args, **kwargs):
        raise RedisConnectionError("redis down")

    async def ping(self, *args, **kwargs):
        raise RedisConnectionError("redis down")


async def test_stream_replays_all_events_of_finished_task(harness_factory):
    async with harness_factory() as h:
        created = await h.create()
        await h.wait_status(created["task_id"], "succeeded")
        events = await h.events(created["task_id"])

    assert events[0]["event"] == "task.snapshot"
    assert events[0]["id"] is None
    assert events[0]["data"]["status"] == "succeeded"
    names = [e["event"] for e in events[1:]]
    assert names == ["task.queued", "task.started", "research.progress", "report.delta", "task.completed"]
    sequences = [e["data"]["sequence"] for e in events[1:]]
    assert sequences == [1, 2, 3, 4, 5]
    assert all(e["id"] for e in events[1:])
    assert all(e["data"]["run_id"] == created["run_id"] for e in events[1:])
    assert events[-1]["data"]["payload"] == {"report_chars": len("# Report\n\nwhat is mvp-0"), "source_count": 2, "cost_usd": 0.01}


async def test_stream_resumes_after_last_event_id(harness_factory):
    async with harness_factory() as h:
        created = await h.create()
        await h.wait_status(created["task_id"], "succeeded")
        full = await h.events(created["task_id"])
        started_id = next(e["id"] for e in full if e["event"] == "task.started")
        resumed = await h.events(created["task_id"], last_event_id=started_id)

    assert resumed[0]["event"] == "task.snapshot"
    assert resumed[0]["data"]["events_truncated"] is False
    assert [e["event"] for e in resumed[1:]] == ["research.progress", "report.delta", "task.completed"]


async def test_stream_flags_truncation_when_last_event_id_expired(harness_factory):
    async with harness_factory() as h:
        created = await h.create()
        await h.wait_status(created["task_id"], "succeeded")
        resumed = await h.events(created["task_id"], last_event_id="1-0")

    assert resumed[0]["data"]["events_truncated"] is True
    assert resumed[1]["event"] == "task.queued"


async def test_redis_outage_does_not_fail_the_run(harness_factory):
    async with harness_factory(redis=BrokenRedis(decode_responses=True)) as h:
        created = await h.create()
        body = await h.wait_status(created["task_id"], "succeeded")
        events = await h.events(created["task_id"])
        ready = await h.client.get("/health/ready")

    assert body["report"]["content"]
    # Stream unavailable: snapshot, then the terminal event synthesized from MySQL.
    assert [e["event"] for e in events] == ["task.snapshot", "task.completed"]
    assert events[-1]["data"]["status"] == "succeeded"
    assert ready.status_code == 503
    assert ready.json()["checks"]["redis"] == "unavailable"


async def test_event_stream_requires_auth(harness_factory):
    async with harness_factory() as h:
        created = await h.create()
        response = await h.client.get(f"/api/v1/tasks/{created['task_id']}/events")
        await h.wait_status(created["task_id"], "succeeded")
    assert response.status_code == 401
    assert AUTH  # keep import used for readability of the suite
