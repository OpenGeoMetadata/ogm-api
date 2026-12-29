import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.services.ogm_harvest import harvest
from app.services.ogm_harvest.aardvark_reader import ScanStatus, read_aardvark_records
from app.services.ogm_harvest.withdrawals import Withdrawal, read_withdrawals
from db.database import database
from db.models import resources


def test_umass_root_and_log(tmp_path):
    repo = tmp_path / "edu.umass"
    image = repo / "Imagery/1951/photo.json"
    image.parent.mkdir(parents=True)
    image.write_text(json.dumps({"id": "photo", "gbl_mdVersion_s": "Aardvark"}))
    log = repo / "withdrawn.json"
    assert not read_withdrawals(repo).entries
    log.write_text(
        json.dumps(
            {
                "ogm_version": "1.2",
                "gbl_mdVersion_s": "Aardvark",
                "withdrawn": [
                    {"id": "old", "date": "2026-03-02", "reason": "duplicate"},
                    {"id": "old", "date": "2026-03-03T09:30Z", "reason": "unknown"},
                    {
                        "id": "a:b/c",
                        "date": "2026-03-03T09:30:13.12-05:00",
                        "reason": "privacy",
                        "is_replaced_by": ["new"],
                        "note": "internal",
                    },
                    {"id": "extra ", "date": "2026-01-02"},
                    {"id": "bad\nkey", "date": "2026-01-02"},
                    {"id": "bad-date", "date": "2026-02-30"},
                    {"id": "undated"},
                    None,
                ],
            }
        ),
        encoding="utf-8-sig",
    )
    result = read_withdrawals(repo)
    assert result.invalid == 5
    assert result.entries == {
        "old": Withdrawal("2026-03-03T09:30Z", "other"),
        "a:b/c": Withdrawal("2026-03-03T09:30:13.12-05:00", "privacy"),
    }
    scan = ScanStatus()
    assert [r.source_path for r in read_aardvark_records(repo, scan=scan)] == [
        "Imagery/1951/photo.json"
    ]
    assert scan.complete and not scan.errors


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff",
        b"{",
        b"[]",
        b'{"withdrawn":{}}',
        b'{"ogm_version":"2.0","withdrawn":[{"id":"x","date":"2026-01-02"}]}',
    ],
)
def test_bad_log_is_skipped(tmp_path, raw, caplog):
    (tmp_path / "withdrawn.json").write_bytes(raw)
    result = read_withdrawals(tmp_path)
    assert result.invalid and not result.entries
    assert "Skipping withdrawal log" in caplog.text


@pytest.mark.integration
@pytest.mark.asyncio(scope="session")
async def test_harvest_withdrawal_lifecycle(monkeypatch, tmp_path):
    """Use the real importer, membership checks and publication state in PostgreSQL."""
    from scripts.reindex_atomic import _db_id_batch

    name, other = "edu.withdraw-test", "edu.other-test"
    gone, live, shared, absent, foreign = [f"test-wd-{i}" for i in range(5)]
    monkeypatch.setenv("OGM_DUMP_BASE_DIR", str(tmp_path / "dumps"))
    monkeypatch.setenv("OGM_THUMBNAIL_REFRESH_ENABLED", "false")
    monkeypatch.setattr(harvest, "sync_repo_search", AsyncMock(return_value={"errors": 0}))
    monkeypatch.setattr(
        harvest.OGMRepoSync,
        "ensure_repo",
        lambda self, repo: SimpleNamespace(repo_dir=tmp_path / repo, head_sha="abc", action="pull"),
    )

    def publish(repo, ids):
        root = tmp_path / repo / "metadata-aardvark"
        root.mkdir(parents=True, exist_ok=True)
        (root / "records.json").write_text(
            json.dumps(
                [{"id": rid, "gbl_mdVersion_s": "Aardvark", "dct_title_s": rid} for rid in ids]
            )
        )

    async def states():
        return {
            row["id"]: row["publication_state"]
            for row in await database.fetch_all(
                select(resources.c.id, resources.c.publication_state).where(
                    resources.c.id.in_([gone, live, shared, absent, foreign])
                )
            )
        }

    if not database.is_connected:
        await database.connect()
    async with database.transaction(force_rollback=True):
        publish(name, [gone, live, shared, absent])
        publish(other, [shared, foreign])
        for source in (name, other):
            await harvest.OGMHarvestRepository().upsert_repo(ogm_repo_name=source)
            await harvest.harvest_repo(source)
        publish(name, [live])
        (tmp_path / name / "withdrawn.json").write_text(
            json.dumps(
                {
                    "ogm_version": "1.0",
                    "withdrawn": [
                        {"id": rid, "date": "2026-03-14"} for rid in [gone, live, shared, foreign]
                    ],
                }
            )
        )
        broken = tmp_path / name / "metadata-aardvark/broken.json"
        broken.write_text("{")
        stats = (await harvest.harvest_repo(name))["stats"]
        assert stats["withdrawals"]["deferred"] == 4
        assert (await states())[gone] == "published"

        broken.unlink()
        stats = (await harvest.harvest_repo(name))["stats"]
        assert stats["withdrawals"] == {
            "entries": 4,
            "invalid": 0,
            "applied": 1,
            "still_published": 2,
        }
        assert await states() == {
            gone: "withdrawn",
            live: "published",
            shared: "published",
            absent: "published",
            foreign: "published",
        }
        # Even a full rebuild including drafts must not restore the deleted ID.
        ids = await _db_id_batch("test-wd-", 10, published_only=False, use_b1g_pub_state=False)
        assert gone not in ids and live in ids and absent in ids
        assert (await harvest.harvest_repo(name))["stats"]["withdrawals"]["applied"] == 0
        publish(name, [live, gone])
        await harvest.harvest_repo(name)
        assert (await states())[gone] == "published"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_resource_routes_check_withdrawal_before_cached_response():
    from uuid import uuid4

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api.v1.endpoint_modules.resources import engine, router

    rid = f"test-withdrawn-{uuid4()}"
    app = FastAPI()
    app.include_router(router)
    async with engine.begin() as conn:
        await conn.execute(resources.insert().values(id=rid, publication_state="withdrawn"))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for suffix in ("", "/metadata", "/downloads"):
                response = await client.get(f"/resources/{rid}{suffix}")
                assert response.status_code == 404
                assert response.json()["detail"] == "Resource not found"
    finally:
        async with engine.begin() as conn:
            await conn.execute(resources.delete().where(resources.c.id == rid))
