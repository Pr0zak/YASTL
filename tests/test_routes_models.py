"""Tests for app.api.routes_models API endpoints."""

import pytest
import aiosqlite

from tests.conftest import insert_test_model


@pytest.mark.asyncio
class TestListModels:
    async def test_empty_list(self, client):
        """GET /api/models should return empty list when no models exist."""
        resp = await client.get("/api/models")
        assert resp.status_code == 200
        data = resp.json()
        assert data["models"] == []
        assert data["total"] == 0

    async def test_list_with_models(self, client):
        """GET /api/models should return inserted models."""
        db_path = client._db_path
        await insert_test_model(db_path, name="cube", file_path="/tmp/cube.stl")
        await insert_test_model(db_path, name="sphere", file_path="/tmp/sphere.stl")

        resp = await client.get("/api/models")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 2
        assert len(data["models"]) == 2

    async def test_pagination_limit(self, client):
        """GET /api/models should respect limit parameter."""
        db_path = client._db_path
        for i in range(5):
            await insert_test_model(
                db_path, name=f"model_{i}", file_path=f"/tmp/m{i}.stl"
            )

        resp = await client.get("/api/models?limit=2")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 5
        assert len(data["models"]) == 2

    async def test_pagination_offset(self, client):
        """GET /api/models should respect offset parameter."""
        db_path = client._db_path
        for i in range(5):
            await insert_test_model(
                db_path, name=f"model_{i}", file_path=f"/tmp/m{i}.stl"
            )

        resp = await client.get("/api/models?limit=2&offset=3")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 5
        assert len(data["models"]) == 2

    async def test_group_zips_reports_total_files(self, client):
        """Grouped zips count once in ``total``; ``total_files`` counts every file."""
        db_path = client._db_path
        await insert_test_model(db_path, name="loose", file_path="/tmp/loose.stl")
        for i in range(3):
            await insert_test_model(
                db_path, name=f"part_{i}", file_path=f"/tmp/kit.zip/p{i}.stl",
                zip_path="/tmp/kit.zip",
            )

        await insert_test_model(
            db_path, name="solo", file_path="/tmp/solo.zip/solo.stl",
            zip_path="/tmp/solo.zip",
        )

        resp = await client.get("/api/models?group_zips=true")
        assert resp.status_code == 200
        data = resp.json()
        # loose file + one card for kit.zip + the single-model zip, which
        # must not be hidden just because it is inside an archive
        assert data["total"] == 3
        assert data["total_files"] == 5
        assert "solo" in {m["name"] for m in data["models"]}

        resp = await client.get("/api/models")
        data = resp.json()
        assert data["total"] == 5
        assert data["total_files"] == 5

    async def test_filter_by_format(self, client):
        """GET /api/models?format=OBJ should filter by format."""
        db_path = client._db_path
        await insert_test_model(
            db_path, name="cube", file_path="/tmp/cube.stl", file_format="STL"
        )
        await insert_test_model(
            db_path, name="sphere", file_path="/tmp/sphere.obj", file_format="obj"
        )

        resp = await client.get("/api/models?format=obj")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1
        assert data["models"][0]["name"] == "sphere"

    async def test_filter_by_tag(self, client):
        """GET /api/models?tag=red should filter models by tag."""
        db_path = client._db_path
        model_id = await insert_test_model(
            db_path, name="tagged", file_path="/tmp/tagged.stl"
        )
        await insert_test_model(
            db_path, name="untagged", file_path="/tmp/untagged.stl"
        )

        # Add a tag to the first model
        async with aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute(
                "INSERT INTO tags (name) VALUES ('red')"
            )
            tag_id = cursor.lastrowid
            await conn.execute(
                "INSERT INTO model_tags (model_id, tag_id) VALUES (?, ?)",
                (model_id, tag_id),
            )
            await conn.commit()

        resp = await client.get("/api/models?tag=red")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1
        assert data["models"][0]["name"] == "tagged"

    async def test_filter_by_category_ids_includes_descendants(self, client):
        """category_ids filters by id and includes child categories."""
        db_path = client._db_path
        in_parent = await insert_test_model(db_path, name="parent_m", file_path="/tmp/p.stl")
        in_child = await insert_test_model(db_path, name="child_m", file_path="/tmp/c.stl")
        in_other = await insert_test_model(db_path, name="other_m", file_path="/tmp/o.stl")
        # A second category with the same name must not leak in.
        async with aiosqlite.connect(db_path) as conn:
            parent = (await conn.execute(
                "INSERT INTO categories (name) VALUES ('files')")).lastrowid
            child = (await conn.execute(
                "INSERT INTO categories (name, parent_id) VALUES ('sub', ?)", (parent,))).lastrowid
            other = (await conn.execute(
                "INSERT INTO categories (name) VALUES ('files')")).lastrowid
            for mid, cid in ((in_parent, parent), (in_child, child), (in_other, other)):
                await conn.execute(
                    "INSERT INTO model_categories (model_id, category_id) VALUES (?, ?)",
                    (mid, cid),
                )
            await conn.commit()

        resp = await client.get(f"/api/models?category_ids={parent}")
        assert resp.status_code == 200
        names = {m["name"] for m in resp.json()["models"]}
        assert names == {"parent_m", "child_m"}


@pytest.mark.asyncio
class TestGetModel:
    async def test_get_existing_model(self, client):
        """GET /api/models/{id} should return the model."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="dragon")

        resp = await client.get(f"/api/models/{model_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "dragon"
        assert data["id"] == model_id
        assert "tags" in data
        assert "categories" in data

    async def test_get_nonexistent_model(self, client):
        """GET /api/models/999 should return 404."""
        resp = await client.get("/api/models/999")
        assert resp.status_code == 404


@pytest.mark.asyncio
class TestUpdateModel:
    async def test_update_name(self, client):
        """PUT /api/models/{id} should update the model name."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="old_name")

        resp = await client.put(
            f"/api/models/{model_id}",
            json={"name": "new_name"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "new_name"

    async def test_update_description(self, client):
        """PUT /api/models/{id} should update the description."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="model")

        resp = await client.put(
            f"/api/models/{model_id}",
            json={"description": "updated description"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["description"] == "updated description"

    async def test_update_both_fields(self, client):
        """PUT /api/models/{id} should update both name and description."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="old")

        resp = await client.put(
            f"/api/models/{model_id}",
            json={"name": "new", "description": "new desc"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "new"
        assert data["description"] == "new desc"

    async def test_update_no_fields(self, client):
        """PUT /api/models/{id} with empty body should return 400."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="model")

        resp = await client.put(f"/api/models/{model_id}", json={})
        assert resp.status_code == 400

    async def test_update_nonexistent_model(self, client):
        """PUT /api/models/999 should return 404."""
        resp = await client.put("/api/models/999", json={"name": "new"})
        assert resp.status_code == 404


@pytest.mark.asyncio
class TestDeleteModel:
    async def test_delete_existing(self, client):
        """DELETE /api/models/{id} should delete the model."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="to_delete")

        resp = await client.delete(f"/api/models/{model_id}")
        assert resp.status_code == 200

        # Verify it's gone
        resp = await client.get(f"/api/models/{model_id}")
        assert resp.status_code == 404

    async def test_delete_nonexistent(self, client):
        """DELETE /api/models/999 should return 404."""
        resp = await client.delete("/api/models/999")
        assert resp.status_code == 404


@pytest.mark.asyncio
class TestFindDuplicates:
    async def test_no_duplicates(self, client):
        """GET /api/models/duplicates should return empty when no duplicates."""
        resp = await client.get("/api/models/duplicates")
        assert resp.status_code == 200
        data = resp.json()
        assert data["duplicate_groups"] == []
        assert data["total_groups"] == 0

    async def test_with_duplicates(self, client):
        """GET /api/models/duplicates should find groups of duplicate files."""
        db_path = client._db_path
        shared_hash = "deadbeef" * 4
        await insert_test_model(
            db_path, name="dup1", file_path="/tmp/dup1.stl", file_hash=shared_hash
        )
        await insert_test_model(
            db_path, name="dup2", file_path="/tmp/dup2.stl", file_hash=shared_hash
        )
        await insert_test_model(
            db_path, name="unique", file_path="/tmp/unique.stl", file_hash="unique_hash"
        )

        resp = await client.get("/api/models/duplicates")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_groups"] == 1
        assert len(data["duplicate_groups"]) == 1
        assert data["duplicate_groups"][0]["count"] == 2


@pytest.mark.asyncio
class TestDownloadModel:
    async def test_download_existing_model(self, client, create_stl):
        """GET /api/models/{id}/download should return the file as attachment."""
        db_path = client._db_path
        scan_dir = client._scan_dir

        # Create a real STL file on disk
        stl_path = scan_dir / "cube.stl"
        create_stl(stl_path)

        model_id = await insert_test_model(
            db_path, name="cube", file_path=str(stl_path), file_format="stl"
        )

        resp = await client.get(f"/api/models/{model_id}/download")
        assert resp.status_code == 200
        assert "attachment" in resp.headers.get("content-disposition", "")
        assert "cube.stl" in resp.headers.get("content-disposition", "")

    async def test_download_preserves_extension(self, client, create_stl):
        """Download filename should include the correct file extension."""
        db_path = client._db_path
        scan_dir = client._scan_dir

        stl_path = scan_dir / "my_model.stl"
        create_stl(stl_path)

        # Model name without extension — download should add it
        model_id = await insert_test_model(
            db_path, name="my_model", file_path=str(stl_path), file_format="stl"
        )

        resp = await client.get(f"/api/models/{model_id}/download")
        assert resp.status_code == 200
        assert "my_model.stl" in resp.headers.get("content-disposition", "")

    async def test_download_with_cosmetic_filename(self, client, create_stl):
        """The /download/{filename} variant serves the same file.

        Slicer URL schemes (Bambu/Orca/Prusa) sniff the format from the URL
        path extension, so the frontend appends a cosmetic filename.
        """
        db_path = client._db_path
        scan_dir = client._scan_dir

        stl_path = scan_dir / "cube.stl"
        create_stl(stl_path)

        model_id = await insert_test_model(
            db_path, name="cube", file_path=str(stl_path), file_format="stl"
        )

        plain = await client.get(f"/api/models/{model_id}/download")
        suffixed = await client.get(f"/api/models/{model_id}/download/anything.stl")
        assert suffixed.status_code == 200
        assert suffixed.content == plain.content
        assert "attachment" in suffixed.headers.get("content-disposition", "")

    async def test_download_nonexistent_model(self, client):
        """GET /api/models/999/download should return 404."""
        resp = await client.get("/api/models/999/download")
        assert resp.status_code == 404

    async def test_download_missing_file_on_disk(self, client):
        """Download should return 404 when file_path doesn't exist on disk."""
        db_path = client._db_path
        model_id = await insert_test_model(
            db_path, name="gone", file_path="/tmp/nonexistent_file.stl"
        )

        resp = await client.get(f"/api/models/{model_id}/download")
        assert resp.status_code == 404


@pytest.mark.asyncio
class TestModelTags:
    async def test_add_tags(self, client):
        """POST /api/models/{id}/tags should add tags to a model."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="model")

        resp = await client.post(
            f"/api/models/{model_id}/tags",
            json={"tags": ["red", "blue"]},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "red" in data["tags"]
        assert "blue" in data["tags"]

    async def test_add_tags_invalid_body(self, client):
        """POST /api/models/{id}/tags with invalid body should return 400."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="model")

        resp = await client.post(
            f"/api/models/{model_id}/tags", json={"tags": []}
        )
        assert resp.status_code == 400

    async def test_add_tags_nonexistent_model(self, client):
        """POST /api/models/999/tags should return 404."""
        resp = await client.post(
            "/api/models/999/tags", json={"tags": ["red"]}
        )
        assert resp.status_code == 404

    async def test_remove_tag(self, client):
        """DELETE /api/models/{id}/tags/{name} should remove the tag."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="model")

        # First add a tag
        await client.post(
            f"/api/models/{model_id}/tags", json={"tags": ["red"]}
        )

        # Then remove it
        resp = await client.delete(f"/api/models/{model_id}/tags/red")
        assert resp.status_code == 200

    async def test_remove_nonexistent_tag(self, client):
        """DELETE /api/models/{id}/tags/nonexistent should return 404."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="model")

        resp = await client.delete(f"/api/models/{model_id}/tags/nonexistent")
        assert resp.status_code == 404


@pytest.mark.asyncio
class TestModelCategories:
    async def test_add_category(self, client):
        """POST /api/models/{id}/categories should add a category."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="model")

        # Create a category first
        async with aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute(
                "INSERT INTO categories (name) VALUES ('Figurines')"
            )
            cat_id = cursor.lastrowid
            await conn.commit()

        resp = await client.post(
            f"/api/models/{model_id}/categories",
            json={"category_id": cat_id},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "Figurines" in data["categories"]

    async def test_add_category_missing_id(self, client):
        """POST /api/models/{id}/categories without category_id returns 400."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="model")

        resp = await client.post(
            f"/api/models/{model_id}/categories", json={}
        )
        assert resp.status_code == 400

    async def test_remove_category(self, client):
        """DELETE /api/models/{id}/categories/{cat_id} should remove it."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="model")

        # Create and assign a category
        async with aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute(
                "INSERT INTO categories (name) VALUES ('Tools')"
            )
            cat_id = cursor.lastrowid
            await conn.execute(
                "INSERT INTO model_categories (model_id, category_id) VALUES (?, ?)",
                (model_id, cat_id),
            )
            await conn.commit()

        resp = await client.delete(
            f"/api/models/{model_id}/categories/{cat_id}"
        )
        assert resp.status_code == 200

    async def test_remove_nonexistent_category_link(self, client):
        """Removing a category not linked should return 404."""
        db_path = client._db_path
        model_id = await insert_test_model(db_path, name="model")

        resp = await client.delete(f"/api/models/{model_id}/categories/999")
        assert resp.status_code == 404


@pytest.mark.asyncio
class TestThumbnailPathResolution:
    """thumbnail_path stores a bare filename — it must be resolved
    against the thumbnail directory, not treated as an absolute path."""

    async def test_thumbnail_served_from_bare_filename(self, client, monkeypatch):
        import aiosqlite
        from app.config import settings as app_settings

        db_path = client._db_path
        thumb_dir = client._thumb_dir
        monkeypatch.setattr(
            app_settings, "MODEL_LIBRARY_THUMBNAIL_PATH", thumb_dir
        )
        (thumb_dir / "model_x.png").write_bytes(b"\x89PNG-fake")

        model_id = await insert_test_model(
            db_path, name="thumbed", file_path="/tmp/thumbed.stl"
        )
        async with aiosqlite.connect(db_path) as conn:
            await conn.execute(
                "UPDATE models SET thumbnail_path = 'model_x.png' WHERE id = ?",
                (model_id,),
            )
            await conn.commit()

        resp = await client.get(f"/api/models/{model_id}/thumbnail")
        assert resp.status_code == 200
        assert resp.content == b"\x89PNG-fake"

    async def test_delete_removes_resolved_thumbnail(
        self, client, create_stl, monkeypatch
    ):
        import aiosqlite
        from app.config import settings as app_settings

        db_path = client._db_path
        scan_dir = client._scan_dir
        thumb_dir = client._thumb_dir
        monkeypatch.setattr(
            app_settings, "MODEL_LIBRARY_THUMBNAIL_PATH", thumb_dir
        )
        thumb_file = thumb_dir / "model_del.png"
        thumb_file.write_bytes(b"png")

        stl_path = scan_dir / "delme.stl"
        create_stl(stl_path)
        model_id = await insert_test_model(
            db_path, name="delme", file_path=str(stl_path)
        )
        async with aiosqlite.connect(db_path) as conn:
            await conn.execute(
                "UPDATE models SET thumbnail_path = 'model_del.png' WHERE id = ?",
                (model_id,),
            )
            await conn.commit()

        resp = await client.delete(f"/api/models/{model_id}")
        assert resp.status_code == 200
        assert not thumb_file.exists()


@pytest.mark.asyncio
class TestPrintTracking:
    async def test_log_and_undo_print(self, client):
        db_path = client._db_path
        mid = await insert_test_model(db_path, name="printable")

        r = await client.post(f"/api/models/{mid}/print")
        assert r.status_code == 200
        assert r.json()["print_count"] == 1
        assert r.json()["last_printed_at"] is not None

        r = await client.post(f"/api/models/{mid}/print")
        assert r.json()["print_count"] == 2

        r = await client.delete(f"/api/models/{mid}/print")
        assert r.json()["print_count"] == 1

        r = await client.delete(f"/api/models/{mid}/print")
        assert r.json()["print_count"] == 0
        assert r.json()["last_printed_at"] is None

    async def test_print_nonexistent(self, client):
        r = await client.post("/api/models/999999/print")
        assert r.status_code == 404


@pytest.mark.asyncio
class TestNearDuplicates:
    async def test_same_geometry_different_hash(self, client):
        db_path = client._db_path
        # Two models: identical vertex/face counts, DIFFERENT hashes
        import aiosqlite
        async with aiosqlite.connect(db_path) as conn:
            await conn.execute(
                "INSERT INTO models (name,file_path,file_format,status,vertex_count,face_count,file_hash) "
                "VALUES ('a','/a.stl','STL','active',1000,500,'hashA')"
            )
            await conn.execute(
                "INSERT INTO models (name,file_path,file_format,status,vertex_count,face_count,file_hash) "
                "VALUES ('b','/b.obj','OBJ','active',1000,500,'hashB')"
            )
            # a third unrelated model
            await conn.execute(
                "INSERT INTO models (name,file_path,file_format,status,vertex_count,face_count,file_hash) "
                "VALUES ('c','/c.stl','STL','active',77,33,'hashC')"
            )
            await conn.commit()

        resp = await client.get("/api/models/near-duplicates")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_groups"] == 1
        g = data["near_duplicate_groups"][0]
        assert g["count"] == 2
        assert {m["file_hash"] for m in g["models"]} == {"hashA", "hashB"}

    async def test_exact_dupes_not_near(self, client):
        # Same geometry AND same hash = exact dup, not a near-dup
        db_path = client._db_path
        import aiosqlite
        async with aiosqlite.connect(db_path) as conn:
            for nm in ("x", "y"):
                await conn.execute(
                    "INSERT INTO models (name,file_path,file_format,status,vertex_count,face_count,file_hash) "
                    f"VALUES ('{nm}','/{nm}.stl','STL','active',10,5,'same')"
                )
            await conn.commit()
        resp = await client.get("/api/models/near-duplicates")
        assert resp.json()["total_groups"] == 0


@pytest.mark.asyncio
class TestLicense:
    async def test_set_and_clear_license(self, client):
        db_path = client._db_path
        mid = await insert_test_model(db_path, name="m", file_path="/m.stl")
        r = await client.put(f"/api/models/{mid}", json={"license": "CC-BY 4.0"})
        assert r.status_code == 200
        assert r.json()["license"] == "CC-BY 4.0"
        # clear
        r = await client.put(f"/api/models/{mid}", json={"license": ""})
        assert r.json()["license"] is None


@pytest.mark.asyncio
class TestVariantPairing:
    async def test_link_creates_group_and_is_symmetric(self, client):
        db_path = client._db_path
        a = await insert_test_model(db_path, name="dragon-supported", file_path="/tmp/a.stl")
        b = await insert_test_model(db_path, name="dragon-unsupported", file_path="/tmp/b.stl")

        r = await client.post(f"/api/models/{a}/variants", json={"variant_id": b})
        assert r.status_code == 200
        variants = r.json()["variants"]
        assert [v["id"] for v in variants] == [b]

        # Symmetric: b sees a
        r = await client.get(f"/api/models/{b}")
        assert [v["id"] for v in r.json()["variants"]] == [a]

    async def test_link_is_transitive_via_merge(self, client):
        db_path = client._db_path
        a = await insert_test_model(db_path, name="a", file_path="/tmp/a.stl")
        b = await insert_test_model(db_path, name="b", file_path="/tmp/b.stl")
        c = await insert_test_model(db_path, name="c", file_path="/tmp/c.stl")

        await client.post(f"/api/models/{a}/variants", json={"variant_id": b})
        await client.post(f"/api/models/{b}/variants", json={"variant_id": c})

        r = await client.get(f"/api/models/{a}")
        assert sorted(v["id"] for v in r.json()["variants"]) == sorted([b, c])

    async def test_cannot_link_self(self, client):
        db_path = client._db_path
        a = await insert_test_model(db_path, name="a", file_path="/tmp/a.stl")
        r = await client.post(f"/api/models/{a}/variants", json={"variant_id": a})
        assert r.status_code == 400

    async def test_unlink_and_singleton_collapse(self, client):
        db_path = client._db_path
        a = await insert_test_model(db_path, name="a", file_path="/tmp/a.stl")
        b = await insert_test_model(db_path, name="b", file_path="/tmp/b.stl")
        await client.post(f"/api/models/{a}/variants", json={"variant_id": b})

        # Unlink b from a's group; group drops to one member and collapses.
        r = await client.delete(f"/api/models/{a}/variants/{b}")
        assert r.status_code == 200
        assert r.json()["variants"] == []
        r = await client.get(f"/api/models/{a}")
        assert r.json()["variant_group_id"] is None
        r = await client.get(f"/api/models/{b}")
        assert r.json()["variant_group_id"] is None

    async def test_candidates_excludes_self_and_group(self, client):
        db_path = client._db_path
        a = await insert_test_model(db_path, name="widget-a", file_path="/tmp/a.stl")
        b = await insert_test_model(db_path, name="widget-b", file_path="/tmp/b.stl")
        c = await insert_test_model(db_path, name="widget-c", file_path="/tmp/c.stl")
        await client.post(f"/api/models/{a}/variants", json={"variant_id": b})

        r = await client.get(f"/api/models/{a}/variant-candidates?q=widget")
        ids = [x["id"] for x in r.json()["candidates"]]
        assert a not in ids and b not in ids  # self + grouped excluded
        assert c in ids
