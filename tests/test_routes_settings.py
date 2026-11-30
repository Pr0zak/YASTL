"""Tests for the background-job listing in routes_settings."""

import pytest


@pytest.mark.asyncio
async def test_jobs_lists_only_running_jobs(client, monkeypatch):
    from app.api import routes_settings

    assert (await client.get("/api/settings/jobs")).json() == {"jobs": []}
    monkeypatch.setitem(routes_settings._preview_progress, "running", True)
    monkeypatch.setitem(routes_settings._preview_progress, "total", 10)
    monkeypatch.setitem(routes_settings._preview_progress, "completed", 3)
    jobs = (await client.get("/api/settings/jobs")).json()["jobs"]
    assert jobs == [{"key": "previews", "label": "Generating 3D previews",
                     "total": 10, "completed": 3}]
