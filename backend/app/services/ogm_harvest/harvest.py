from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from app.services.ogm_harvest.aardvark_reader import ScanStatus, read_aardvark_records
from app.services.ogm_harvest.dumps import OGMHarvestDumpWriter
from app.services.ogm_harvest.importer import OGMResourceImporter
from app.services.ogm_harvest.repo_sync import OGMRepoSync
from app.services.ogm_harvest.repository import OGMHarvestRepository
from app.services.ogm_harvest.search_index import sync_repo_search
from app.services.ogm_harvest.withdrawals import read_withdrawals
from app.services.thumbnail_refresh_service import refresh_thumbnail_cache_for_changed_resources

logger = logging.getLogger(__name__)


async def harvest_repo(
    repo_name: str,
    trigger: str = "manual",
    checkout_base_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Harvest a single OpenGeoMetadata repo into Postgres.

    Returns a dict with run_id, repo, commit, stats, and missing_count.
    """
    repo = OGMHarvestRepository()
    await repo.ensure_repo(repo_name)
    configured = await repo.get_repo(repo_name)
    if configured and (
        not configured.get("ogm_enabled", True)
        or (configured.get("ogm_tags") or {}).get("ogm_archived", False)
    ):
        return {"ogm_repo_name": repo_name, "status": "skipped", "reason": "disabled or archived"}

    syncer = OGMRepoSync(base_dir=checkout_base_dir)
    importer = OGMResourceImporter(repo=repo)

    await repo.mark_repo_harvest_started(repo_name)
    run_id = await repo.create_harvest_run(ogm_repo_name=repo_name, ogm_trigger=trigger)
    run_started_at = datetime.utcnow()
    # Cancel any older stuck/duplicate "running" runs for this repo so status pages stay sane.
    await repo.cancel_other_running_runs(
        repo_name, keep_ogm_id=run_id, reason=f"superseded by run {run_id}"
    )

    try:
        await repo.update_harvest_run(
            ogm_id=run_id,
            ogm_stats_json={"stage": "sync", "updated_at": datetime.utcnow().isoformat() + "Z"},
        )
        logger.info("OGM harvest_repo: syncing repo %s (run_id=%s)", repo_name, run_id)
        sync_result = await asyncio.to_thread(syncer.ensure_repo, repo_name)
        head_sha = sync_result.head_sha

        # Dump + streaming import
        dump_writer = OGMHarvestDumpWriter(repo_name=repo_name, run_id=run_id)
        repo_dir = Path(sync_result.repo_dir)
        log = read_withdrawals(repo_dir)
        scan = ScanStatus()
        record_stream = (
            (ref.record, ref.source_path) for ref in read_aardvark_records(repo_dir, scan=scan)
        )

        await repo.update_harvest_run(
            ogm_id=run_id,
            ogm_stats_json={
                "stage": "import",
                "head_sha": head_sha,
                "repo_action": sync_result.action,
                "updated_at": datetime.utcnow().isoformat() + "Z",
            },
        )
        logger.info(
            "OGM harvest_repo: importing records for %s (run_id=%s head_sha=%s action=%s)",
            repo_name,
            run_id,
            head_sha,
            sync_result.action,
        )
        stats = await importer.upsert_stream(
            repo_name=repo_name,
            record_stream=record_stream,
            scan=scan,
            source_commit_sha=head_sha,
            batch_size=500,
            run_started_at=run_started_at,
            ogm_run_id=run_id,
            progress_meta={"head_sha": head_sha, "repo_action": sync_result.action},
        )
        withdrawals = {"entries": len(log.entries), "invalid": log.invalid, "applied": 0}
        if log.entries:
            if not stats.get("scan_complete") or stats["errors"] or stats["skipped"]:
                withdrawals["deferred"] = len(log.entries)
                logger.warning("Deferring withdrawals after incomplete harvest of %s", repo_name)
            else:
                withdrawals.update(
                    await repo.apply_withdrawals(repo_name, run_id, list(log.entries))
                )
                if withdrawals["still_published"]:
                    logger.warning(
                        "%s: retained %d withdrawn IDs still published",
                        repo_name,
                        withdrawals["still_published"],
                    )
        stats["withdrawals"] = withdrawals
        await repo.update_harvest_run(
            ogm_id=run_id,
            ogm_stats_json={
                **stats,
                "stage": "search_index",
                "updated_at": datetime.utcnow().isoformat() + "Z",
            },
        )
        stats["search_index"] = await sync_repo_search(repo_name)
        changed_thumbnail_ids = sorted(importer.changed_thumbnail_resource_ids)
        stats["thumbnail_sources_changed"] = len(changed_thumbnail_ids)
        if changed_thumbnail_ids:
            await repo.update_harvest_run(
                ogm_id=run_id,
                ogm_stats_json={
                    **(stats or {}),
                    "stage": "thumbnail_refresh",
                    "updated_at": datetime.utcnow().isoformat() + "Z",
                },
            )
            try:
                stats[
                    "thumbnail_cache_refresh"
                ] = await refresh_thumbnail_cache_for_changed_resources(changed_thumbnail_ids)
            except Exception as exc:
                logger.warning(
                    "OGM thumbnail cache refresh failed for repo=%s; continuing. err=%s",
                    repo_name,
                    exc,
                )
                stats["thumbnail_cache_refresh"] = {"enabled": True, "error": str(exc)}
        await repo.update_harvest_run(
            ogm_id=run_id,
            ogm_stats_json={
                **(stats or {}),
                "stage": "dumps",
                "updated_at": datetime.utcnow().isoformat() + "Z",
            },
        )
        dump_paths = dump_writer.finalize(
            repo_name=repo_name,
            run_id=run_id,
            head_sha=head_sha,
            stats=stats,
        )

        await repo.finalize_harvest_run(
            ogm_id=run_id,
            ogm_status="success",
            ogm_stats_json=stats,
            ogm_dump_dir=str(dump_paths.run_dir),
        )
        await repo.mark_repo_harvest_completed(
            ogm_repo_name=repo_name,
            ogm_status="success",
            ogm_last_commit_sha=head_sha,
        )

        logger.info(
            "OGM harvest_repo: completed repo=%s run_id=%s imported=%s errors=%s dump_dir=%s",
            repo_name,
            run_id,
            stats.get("imported"),
            stats.get("errors"),
            dump_paths.run_dir,
        )
        return {
            "ogm_run_id": run_id,
            "ogm_repo_name": repo_name,
            "ogm_head_sha": head_sha,
            "ogm_repo_action": sync_result.action,
            "stats": stats,
            "ogm_dump_dir": str(dump_paths.run_dir),
        }
    except Exception as e:
        logger.error("OGM harvest failed for %s: %s", repo_name, e, exc_info=True)
        # Best-effort progress update (do not override finalize_harvest_run fields)
        try:
            await repo.update_harvest_run(
                ogm_id=run_id,
                ogm_stats_json={
                    "stage": "failed",
                    "updated_at": datetime.utcnow().isoformat() + "Z",
                },
                ogm_error=str(e),
            )
        except Exception:
            pass
        await repo.finalize_harvest_run(
            ogm_id=run_id,
            ogm_status="failed",
            ogm_error=str(e),
        )
        await repo.mark_repo_harvest_completed(
            ogm_repo_name=repo_name,
            ogm_status="failed",
            ogm_last_commit_sha=None,
        )
        raise
