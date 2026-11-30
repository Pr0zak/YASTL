"""Writes that change a model's name, description or tags must refresh search."""

import aiosqlite
import pytest

from tests.conftest import insert_test_model


async def _fts_row(db_path: str, model_id: int) -> tuple[str, str, str] | None:
    async with aiosqlite.connect(db_path) as conn:
        cursor = await conn.execute(
            "SELECT name, description, tags FROM models_fts WHERE rowid = ?",
            (model_id,),
        )
        return await cursor.fetchone()


async def _search_ids(client, q: str) -> set[int]:
    resp = await client.get(f"/api/search?q={q}")
    assert resp.status_code == 200
    return {m["id"] for m in resp.json()["models"]}


@pytest.fixture
def stl_bytes(tmp_path, create_stl):
    p = tmp_path / "src.stl"
    create_stl(p)
    return p.read_bytes()


async def _make_library(client, tmp_path) -> int:
    lib_dir = tmp_path / "library"
    lib_dir.mkdir()
    resp = await client.post("/api/libraries", json={"name": "lib", "path": str(lib_dir)})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


@pytest.mark.asyncio
class TestFtsRefresh:
    async def test_upload_description_is_searchable(self, client, stl_bytes, tmp_path):
        library_id = await _make_library(client, tmp_path)
        resp = await client.post(
            "/api/import/upload",
            files={"files": ("widget.stl", stl_bytes, "model/stl")},
            data={"library_id": str(library_id), "description": "a zeppelin hangar"},
        )
        assert resp.status_code == 200, resp.text
        model_id = resp.json()["results"][0]["model_id"]
        assert model_id in await _search_ids(client, "zeppelin")

    async def test_connect_capture_is_searchable(self, client, stl_bytes, tmp_path):
        await client.put(
            "/api/settings", json={"connect_enabled": "true", "connect_token": "tok-123456"}
        )
        library_id = await _make_library(client, tmp_path)
        resp = await client.post(
            "/api/connect/capture",
            headers={"X-YASTL-Token": "tok-123456"},
            files={"file": ("widget.stl", stl_bytes, "model/stl")},
            data={
                "library_id": str(library_id),
                "description": "an ornithopter wing",
                "author": "Quillon",
            },
        )
        assert resp.status_code == 200, resp.text
        model_id = resp.json()["model_ids"][0]
        assert model_id in await _search_ids(client, "ornithopter")
        _, _, tags = await _fts_row(client._db_path, model_id)
        assert "author:Quillon" in tags

    async def test_bulk_auto_tags_reach_the_index(self, client):
        db_path = client._db_path
        model_id = await insert_test_model(
            db_path, name="gear_holder", file_path="/tmp/gear_holder.stl"
        )
        resp = await client.post("/api/bulk/auto-tags", json={"model_ids": [model_id]})
        assert resp.status_code == 200
        assert resp.json()["tags_added"] > 0

        model = (await client.get(f"/api/models/{model_id}")).json()
        _, _, tags = await _fts_row(db_path, model_id)
        for tag in model["tags"]:
            assert tag in tags

    async def test_tag_normalize_updates_the_index(self, client):
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="thing", file_path="/tmp/thing.stl")
        await client.post(f"/api/models/{model_id}/tags", json={"tags": ["(wyvern)"]})

        resp = await client.post("/api/tags/normalize")
        assert resp.status_code == 200
        _, _, tags = await _fts_row(db_path, model_id)
        assert "(wyvern)" not in tags
        assert "wyvern" in tags
