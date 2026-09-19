"""ADR-010: ResearchFlow routes win, and upstream routes stay reachable behind the mount."""
from tests.researchflow.conftest import AUTH


async def test_upstream_routes_remain_available(harness_factory):
    async with harness_factory(mount_upstream=True) as h:
        live = await h.client.get("/health/live")
        ours = await h.client.get("/api/v1/tasks/tsk_missing", headers=AUTH)
        upstream_reports = await h.client.get("/api/reports")
        upstream_index = await h.client.get("/")
        mounted_paths = {getattr(route, "path", None) for route in h.app.routes[-1].app.routes}

    assert live.status_code == 200
    assert ours.status_code == 404 and ours.json()["error"]["code"] == "TASK_NOT_FOUND"
    assert upstream_reports.status_code == 200
    assert upstream_index.status_code == 200
    assert "/ws" in mounted_paths
