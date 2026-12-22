"""Regression tests for the smaller fixes of the December 2026 review."""

import concurrent.futures.process
import zipfile

import aiosqlite
import pytest

from app.services.importer import _parse_attribution, process_uploaded_zip
from tests.conftest import _create_test_stl, insert_test_model


@pytest.mark.parametrize("text", [
    "CC BY-NC-SA 4.0", "CC-BY-NC-ND", "CC BY-NC", "CC BY-SA 3.0", "CC BY 4.0", "CC BY",
])
def test_bare_licence_keeps_its_restrictions(text):
    meta = {"title": None, "source_url": None, "tags": [], "license": None}
    _parse_attribution(f"This work is licensed under {text}", meta)
    assert meta["license"] == text


async def _collection(client, name="Box"):
    return (await client.post("/api/collections", json={"name": name})).json()["id"]


async def test_collection_count_leaves_out_missing_models(client):
    db = client._db_path
    here = await insert_test_model(db, name="a", file_path="/m/a.stl")
    gone = await insert_test_model(db, name="b", file_path="/m/b.stl")
    cid = await _collection(client)
    await client.post(f"/api/collections/{cid}/models", json={"model_ids": [here, gone]})
    async with aiosqlite.connect(db) as conn:
        await conn.execute("UPDATE models SET status = 'missing' WHERE id = ?", (gone,))
        await conn.commit()

    listed = (await client.get("/api/collections")).json()["collections"]
    assert [c["model_count"] for c in listed if c["id"] == cid] == [1]


@pytest.mark.parametrize("bulk", [False, True])
async def test_adding_an_existing_member_is_not_counted(client, bulk):
    db = client._db_path
    a = await insert_test_model(db, name="a", file_path="/m/a.stl")
    b = await insert_test_model(db, name="b", file_path="/m/b.stl")
    cid = await _collection(client)
    await client.post(f"/api/collections/{cid}/models", json={"model_ids": [a]})
    if bulk:
        url, body = "/api/bulk/collections", {"model_ids": [a, b], "collection_id": cid}
    else:
        url, body = f"/api/collections/{cid}/models", {"model_ids": [a, b]}
    assert (await client.post(url, json=body)).json()["added"] == 1


@pytest.mark.parametrize("path", ["/api/models", "/api/search"])
async def test_names_sort_without_regard_to_case(client, path):
    db = client._db_path
    for i, name in enumerate(["Zebra", "apple", "Mango"]):
        await insert_test_model(db, name=name, file_path=f"/m/{i}.stl")
    res = await client.get(path, params={"sort_by": "name", "sort_order": "asc"})
    assert [m["name"] for m in res.json()["models"]] == ["apple", "Mango", "Zebra"]


async def test_repeated_tag_in_filter_still_matches(client):
    db = client._db_path
    model_id = await insert_test_model(db, name="a", file_path="/m/a.stl")
    await client.post("/api/bulk/tags", json={"model_ids": [model_id], "tags": ["dragon"]})
    res = await client.get("/api/models", params={"tags": "dragon,Dragon"})
    assert res.json()["total"] == 1


async def test_thumbnail_regeneration_survives_a_worker_crash(db, tmp_path, monkeypatch):
    from app.api import routes_settings

    for name in ("a", "b"):
        _create_test_stl(tmp_path / f"{name}.stl")
        await insert_test_model(db, name=name, file_path=str(tmp_path / f"{name}.stl"))

    calls = []

    async def job(func, path, out, model_id, *rest, **kwargs):
        calls.append(model_id)
        if len(calls) == 1:
            raise concurrent.futures.process.BrokenProcessPool("killed")
        return f"{model_id}.png"

    monkeypatch.setattr(routes_settings, "run_cpu_job", job)
    await routes_settings._regenerate_all_thumbnails(str(tmp_path), "solid")

    async with aiosqlite.connect(db) as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) FROM models WHERE thumbnail_path IS NOT NULL"
        )
        assert (await cursor.fetchone())[0] == 1
    assert len(calls) == 2


async def test_files_from_an_uploaded_pack_keep_their_own_names(db, tmp_path):
    library = tmp_path / "lib"
    library.mkdir()
    async with aiosqlite.connect(db) as conn:
        cursor = await conn.execute(
            "INSERT INTO libraries (name, path) VALUES ('l', ?)", (str(library),)
        )
        await conn.commit()
    _create_test_stl(tmp_path / "x.stl")

    async def names(zip_name, members):
        pack = tmp_path / zip_name
        with zipfile.ZipFile(pack, "w") as zf:
            for member in members:
                zf.write(tmp_path / "x.stl", member)
        await process_uploaded_zip(pack, cursor.lastrowid, str(library))
        async with aiosqlite.connect(db) as conn:
            rows = await conn.execute("SELECT name FROM models ORDER BY id DESC LIMIT ?",
                                      (len(members),))
            return {r[0] for r in await rows.fetchall()}

    assert await names("Chess_Set.zip", ["king.stl", "queen.stl"]) == {"king", "queen"}
    assert await names("Nice_Vase.zip", ["v1_final.stl"]) == {"Nice Vase"}
